"""平台会话历史工具，运行身份只取自持久 Run。"""

from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.services.thread_history import ThreadHistoryService
from yuxi.modules.extensions.tools.registry import tool


class SearchThreadMessagesInput(BaseModel):
    """限定搜索文本和摘要条数。"""

    query: str = Field(description="要在历史消息中查找的文本。")
    limit: int = Field(default=5, ge=1, le=10, description="最多返回的匹配条数。")


class ReadThreadMessagesInput(BaseModel):
    """选择会话、任务或历史消息窗口。"""

    thread_id: str = Field(min_length=1, description="要读取的会话稳定 ID。")
    turn_id: str | None = Field(default=None, min_length=1, description="指定一轮，默认读该轮最终答复和状态。")
    input_id: str | None = Field(default=None, min_length=1, description="按派发回执定位工作，和 turn_id 二选一。")
    message_id: int | None = Field(default=None, description="可选的历史消息锚点 ID。")
    limit: int = Field(default=1, ge=1, le=20, description="返回消息数，默认 1。")
    include_tools: bool = Field(default=False, description="用户要求查看执行详情时才设为 true。")


@tool(category="builtin", display_name="搜索历史消息", args_schema=SearchThreadMessagesInput)
async def search_thread_messages(query: str, runtime: ToolRuntime, limit: int = 5) -> dict:
    """搜索当前用户和 APP 的活跃会话，返回正文摘要、会话 ID 和消息 ID。"""
    return await _query_history(runtime, ThreadHistoryService.search_messages, query=query, limit=limit)


@tool(category="builtin", display_name="读取历史消息", args_schema=ReadThreadMessagesInput)
async def read_thread_messages(
    thread_id: str,
    runtime: ToolRuntime,
    turn_id: str | None = None,
    input_id: str | None = None,
    message_id: int | None = None,
    limit: int = 1,
    include_tools: bool = False,
) -> dict:
    """默认读取授权会话最近一条用户消息或未发起工具调用的助手消息。

    指定 turn_id 或 input_id 可查该轮最终答复与 task_status。
    用户明确要求查看工具调用和结果时传 include_tools=true。
    """
    return await _query_history(
        runtime,
        ThreadHistoryService.read_messages,
        thread_id=thread_id,
        turn_id=turn_id,
        input_id=input_id,
        message_id=message_id,
        limit=limit,
        include_tools=include_tools,
    )


async def _query_history(runtime: ToolRuntime, operation, **kwargs) -> dict:
    """核实当前执行租约，并用所属会话限定历史可见范围。"""
    from yuxi.modules.agents.services.turns import require_running_session

    context = runtime.context
    if not context.run_id or not context.worker_id:
        return {"status": "error", "error": "历史读取需要有效的运行身份"}
    try:
        async with pg_manager.get_async_session_context() as db:
            _, caller = await require_running_session(db, run_id=context.run_id, uid=context.uid, worker_id=context.worker_id)
            return await operation(ThreadHistoryService(db), uid=caller.uid, app_id=caller.app_id, **kwargs)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
