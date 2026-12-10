"""只收集本会话主模型正常完成的流式调用。"""

from dataclasses import dataclass
from time import monotonic_ns
from uuid import UUID

from yuxi.modules.models.providers.builtin import USAGE_UNTRUSTED_PROVIDER_IDS
from yuxi.modules.models.stream_metrics import ModelStreamObserver, ModelStreamTiming


@dataclass(frozen=True, slots=True)
class _ActiveCall:
    """保存一次在途主模型调用的计时窗口、用量可信度和模型身份。"""

    timing: ModelStreamTiming
    trusted: bool
    model_spec: str


class SessionModelMetrics(ModelStreamObserver):
    """关联同一次模型调用的计时、成功结局与最终供应商用量。"""

    run_inline = True

    def __init__(self):
        """为本次图执行隔离在途调用和可提交的样本。"""
        self._active: dict[UUID, _ActiveCall] = {}
        self.completed: dict[str, dict[str, int | str]] = {}

    async def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
        """只在会话主模型的客户端调用起点启动计时。"""
        metadata = metadata or {}
        if metadata.get("yuxi_session_model"):
            provider = metadata.get("yuxi_provider_id")
            self._active[run_id] = _ActiveCall(
                timing=ModelStreamTiming(monotonic_ns()),
                trusted=bool(provider and provider not in USAGE_UNTRUSTED_PROVIDER_IDS),
                model_spec=str(metadata.get("yuxi_model_spec") or ""),
            )

    def stream_timing(self, run_id: UUID) -> ModelStreamTiming | None:
        """交给 SDK 适配器与此调用对应的计时窗口。"""
        entry = self._active.get(run_id)
        return entry.timing if entry else None

    async def on_llm_end(self, response, *, run_id, **kwargs):
        """仅在调用成功且具有真实流帧时产出会话样本。"""
        entry = self._active.pop(run_id, None)
        if entry is None:
            return
        if entry.timing.first is None or entry.timing.last is None or len(response.generations) != 1 or len(response.generations[0]) != 1:
            return

        sample: dict[str, int | str] = {"ttft_ns": entry.timing.first - entry.timing.started_at}
        if entry.model_spec:
            sample["model_spec"] = entry.model_spec
        usage = response.generations[0][0].message.usage_metadata
        tokens = (usage or {}).get("output_tokens")
        # 窗口从调用起点到最后一帧生成。单帧的 generation_ns 为 0；其后的 usage 与结束帧不在窗口内。
        window_ns = entry.timing.last - entry.timing.started_at
        if entry.trusted and window_ns > 0 and type(tokens) is int and tokens > 0:
            sample.update(generation_ns=entry.timing.last - entry.timing.first, output_tokens=tokens)
        self.completed[str(run_id)] = sample

    async def on_llm_error(self, error, *, run_id, **kwargs):
        """即使 SDK 已交付全部帧，失败调用也只丢弃窗口。"""
        self._active.pop(run_id, None)
