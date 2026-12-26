"""将普通对话或计划任务的结果交付给运行用户的 Inbox。"""

from collections.abc import Awaitable, Callable

from langchain_core.tools import ToolException
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field, model_validator

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.extensions.tools.registry import tool
from yuxi.shared.errors import DomainError


InboxReceiver = Callable[..., Awaitable[dict]]
_inbox_receiver: InboxReceiver | None = None


def register_inbox_receiver(receiver: InboxReceiver) -> None:
    """由拥有 Inbox 业务的模块注册运行时接收实现。"""
    global _inbox_receiver
    _inbox_receiver = receiver


class InboxDeliveryInput(BaseModel):
    """接收用户可见的事件标题和正文。"""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=16000)

    @model_validator(mode="before")
    @classmethod
    def validate_model_arguments(cls, data):
        """仅校验模型参数，LangChain 会在校验后重新传入节点注入的运行上下文。"""
        if isinstance(data, dict) and isinstance(data.get("runtime"), ToolRuntime):
            return {key: value for key, value in data.items() if key != "runtime"}
        return data


@tool(category="builtin", display_name="投递到我的 Inbox", args_schema=InboxDeliveryInput)
async def send_to_inbox(title: str, content: str, runtime: ToolRuntime) -> dict:
    """按用户指示将任务结果投递到本人的助理 Inbox。可在正文中附原文链接。"""
    receiver = _inbox_receiver
    if receiver is None:
        raise ToolException("Inbox 能力未启用")

    context = runtime.context
    try:
        async with pg_manager.get_async_session_context() as db:
            return await receiver(
                db,
                uid=context.uid,
                thread_id=context.thread_id,
                run_id=context.run_id,
                worker_id=context.worker_id,
                call_id=runtime.tool_call_id,
                title=title,
                content=content,
            )
    except DomainError as exc:
        raise ToolException(exc.message) from None
