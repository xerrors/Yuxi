"""助理专用的外发渠道查询工具。"""

from langchain_core.tools import tool
from langgraph.prebuilt.tool_node import ToolRuntime

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.assistant.services.channels import list_send_channels


@tool
async def list_message_channels(runtime: ToolRuntime) -> dict:
    """查询本人助理当前可用的发送渠道，包括网页与已配对的飞书私聊。"""
    context = getattr(runtime, "context", None)
    if not all(getattr(context, field, None) for field in ("uid", "thread_id", "run_id")):
        raise ValueError("查询发送渠道缺少可信运行身份")
    async with pg_manager.get_async_session_context() as db:
        channels = await list_send_channels(db, context.uid, context.thread_id)
        return {"channels": channels}
