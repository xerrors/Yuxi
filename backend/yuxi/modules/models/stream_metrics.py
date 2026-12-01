"""按模型调用采集客户端观察到的流式生成时点。"""

from contextlib import aclosing
from dataclasses import dataclass
from time import monotonic_ns
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessageChunk


@dataclass(slots=True)
class ModelStreamTiming:
    """记录单次调用起点，以及正常耗尽的 SDK 流的首末有效帧。"""

    started_at: int
    first: int | None = None
    last: int | None = None

    async def observe(self, stream):
        """以 SDK yield 为边界，迭代中断时不发布局部窗口。"""
        first = last = None
        async with aclosing(stream):
            async for chunk in stream:
                received_at = monotonic_ns()
                if _is_generated_frame(chunk.message):
                    if first is None:
                        first = received_at
                    last = received_at
                yield chunk
        self.first, self.last = first, last


class ModelStreamObserver(AsyncCallbackHandler):
    """由调用方按 LangChain 调用 ID 选择需要采集的 SDK 流。"""

    def stream_timing(self, run_id: UUID) -> ModelStreamTiming | None:
        """返回这次调用对应的计时窗口。"""
        raise NotImplementedError


class ObserveModelStream:
    """在三个聊天 SDK 的结构化异步 chunk 边界接入会话采样。"""

    async def _astream(self, *args, run_manager=None, **kwargs):
        """转发上游流，存在当前 Run 的观察器时采样。"""
        stream = super()._astream(*args, run_manager=run_manager, **kwargs)
        if run_manager is not None:
            observer = next((handler for handler in run_manager.handlers if isinstance(handler, ModelStreamObserver)), None)
            timing = observer.stream_timing(run_manager.run_id) if observer else None
            if timing is not None:
                candidates = kwargs.get("candidate_count", kwargs.get("n", getattr(self, "n", None)))
                extra_body = kwargs.get("extra_body", getattr(self, "extra_body", None))
                if extra_body:
                    candidates = extra_body.get("n", candidates)
                if candidates in (None, 1):
                    stream = timing.observe(stream)
        async with aclosing(stream):
            async for chunk in stream:
                yield chunk


def _is_generated_frame(message: AIMessageChunk) -> bool:
    """识别有生成载荷的文本、推理、工具参数或完整工具调用。"""
    for block in message.content_blocks:
        kind = block.get("type")
        if (
            (kind == "text" and block.get("text"))
            or (kind == "reasoning" and block.get("reasoning"))
            or (kind in {"tool_call", "server_tool_call"} and block.get("name"))
            or (kind in {"tool_call_chunk", "server_tool_call_chunk"} and block.get("args"))
        ):
            return True
    return any(chunk.get("args") for chunk in message.tool_call_chunks)
