"""用显式时间与帧验证单次模型调用的两个指标。"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from yuxi.modules.agents.runtime.callbacks import session_model_metrics
from yuxi.modules.agents.runtime.callbacks.session_model_metrics import SessionModelMetrics
from yuxi.modules.models import stream_metrics
from yuxi.modules.models.stream_metrics import ObserveModelStream

pytestmark = pytest.mark.asyncio

USAGE = {"output_tokens": 12}


@pytest.fixture
def stream(monkeypatch):
    """用预置纳秒时钟驱动真实采样器。"""
    now = 0
    monkeypatch.setattr(stream_metrics, "monotonic_ns", lambda: now)
    monkeypatch.setattr(session_model_metrics, "monotonic_ns", lambda: now)
    metrics = SessionModelMetrics()

    async def begin(*, provider="openai", primary=True, at=0, model_spec="fixture:chat"):
        nonlocal now
        now = at
        run_id = uuid4()
        metadata = {
            "yuxi_provider_id": provider,
            "yuxi_session_model": primary,
        }
        if model_spec:
            metadata["yuxi_model_spec"] = model_spec
        await metrics.on_chat_model_start(None, [], run_id=run_id, metadata=metadata)
        return run_id

    async def drain(run_id, frames, *, single_candidate=True):
        async def source(self, *args, **kwargs):
            nonlocal now
            for timestamp, payload in frames:
                now = timestamp
                if isinstance(payload, Exception):
                    raise payload
                yield ChatGenerationChunk(message=AIMessageChunk(**payload))

        class Provider:
            """提供测试预置的 SDK 帧。"""

            _astream = source

        class Adapter(ObserveModelStream, Provider):
            """经过生产适配器的采样入口。"""

        manager = SimpleNamespace(run_id=run_id, handlers=[metrics])
        return [chunk async for chunk in Adapter()._astream(run_manager=manager, n=1 if single_candidate else 2)]

    async def finish(run_id, usage):
        """传入该次成功调用最终返回的用量。"""
        result = SimpleNamespace(generations=[[SimpleNamespace(message=SimpleNamespace(usage_metadata=usage))]])
        await metrics.on_llm_end(result, run_id=run_id)
        return metrics.completed.get(str(run_id), {})

    return metrics, begin, drain, finish


async def test_only_generated_frames_bound_sampling_window(stream):
    """首帧为推理，末帧为完整空参数调用，前导和尾帧均在窗口外。"""
    metrics, begin, drain, finish = stream
    run_id = await begin(at=100)
    frames = [
        (110, {"content": ""}),
        (120, {"content": [{"type": "reasoning", "signature": "fixture"}]}),
        (150, {"content": [{"type": "reasoning", "reasoning": "thinking"}]}),
        (175, {"content": "answer"}),
        (200, {"content": "", "tool_call_chunks": [{"id": "x", "name": "tool", "args": ""}]}),
        (210, {"content": "", "tool_call_chunks": [{"args": '{"x":'}]}),
        (240, {"content": [{"type": "tool_call", "id": "y", "name": "tool", "args": {}}]}),
        (400, {"content": "", "usage_metadata": {"input_tokens": 2, "output_tokens": 12, "total_tokens": 14}}),
        (500, {"content": "", "chunk_position": "last"}),
    ]
    assert len(await drain(run_id, frames)) == len(frames)
    assert await finish(run_id, USAGE) == {
        "ttft_ns": 50,
        "model_spec": "fixture:chat",
        "generation_ns": 90,
        "output_tokens": 12,
    }
    assert len(metrics.completed) == 1


@pytest.mark.parametrize(
    ("provider", "primary", "single_candidate", "contents", "usage", "expected"),
    [
        ("openai", True, True, ["", ""], USAGE, {}),
        ("openai", True, True, ["one"], USAGE, {"ttft_ns": 10, "model_spec": "fixture:chat", "generation_ns": 0, "output_tokens": 12}),
        ("openai", True, True, ["one", "two"], None, {"ttft_ns": 10, "model_spec": "fixture:chat"}),
        ("openai", True, True, ["one", "two"], {"output_tokens": True}, {"ttft_ns": 10, "model_spec": "fixture:chat"}),
        ("openai", True, True, ["one", "two"], {"output_tokens": 0}, {"ttft_ns": 10, "model_spec": "fixture:chat"}),
        ("siliconflow", True, True, ["one", "two"], USAGE, {"ttft_ns": 10, "model_spec": "fixture:chat"}),
        ("openai", False, True, ["one", "two"], USAGE, {}),
        ("openai", True, False, ["one", "two"], USAGE, {}),
    ],
)
async def test_ineligible_calls_and_windows(stream, provider, primary, single_candidate, contents, usage, expected):
    """按各自前置条件返回空样本、仅 TTFT，或把单帧跨度记为 0。"""
    metrics, begin, drain, finish = stream
    run_id = await begin(provider=provider, primary=primary)
    await drain(run_id, [(10 * i, {"content": value}) for i, value in enumerate(contents, 1)], single_candidate=single_candidate)
    assert await finish(run_id, usage) == expected


async def test_failed_call_retry_and_another_call_keep_separate_windows(stream):
    """失败流已收到正文也无样本，完成顺序与调用顺序无关。"""
    metrics, begin, drain, finish = stream
    failed = await begin()
    with pytest.raises(ConnectionError, match="fixture"):
        await drain(failed, [(10, {"content": "partial"}), (20, ConnectionError("fixture"))])
    await metrics.on_llm_error(None, run_id=failed)
    retry = await begin(at=100)
    other = await begin(at=110)
    await drain(other, [(130, {"content": "tool result"})])
    await drain(retry, [(140, {"content": "one"}), (180, {"content": "two"})])
    assert metrics.completed.get(str(failed), {}) == {}
    assert await finish(retry, USAGE) == {
        "ttft_ns": 40,
        "model_spec": "fixture:chat",
        "generation_ns": 40,
        "output_tokens": 12,
    }
    assert await finish(other, USAGE) == {"ttft_ns": 20, "model_spec": "fixture:chat", "generation_ns": 0, "output_tokens": 12}


async def test_frame_at_call_start_has_no_positive_window(stream):
    """唯一有效帧与调用起点同时到达时，没有可做分母的正时长。"""
    _, begin, drain, finish = stream
    run_id = await begin(at=0)
    await drain(run_id, [(0, {"content": "one"})])
    assert await finish(run_id, USAGE) == {"ttft_ns": 0, "model_spec": "fixture:chat"}


async def test_cache_replay_without_sdk_frames_has_no_sample(stream):
    """完成回调以及回放 usage 无法单独产生采样。"""
    metrics, begin, _, finish = stream
    run_id = await begin()
    assert await finish(run_id, USAGE) == {}


async def test_sample_without_model_spec_omits_identity(stream):
    """旧调用或缺少模型元数据时，不把空身份写入样本。"""
    metrics, begin, drain, finish = stream
    run_id = await begin(model_spec=None)
    await drain(run_id, [(10, {"content": "one"}), (20, {"content": "two"})])
    sample = await finish(run_id, USAGE)
    assert sample == {"ttft_ns": 10, "generation_ns": 10, "output_tokens": 12}
