"""提供浏览器人工接管入口。"""

from langchain.tools import tool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.services.browser_takeover import describe_browser, publish_takeover
from yuxi.modules.agents.services.sandbox_browser import require_started_browser
from yuxi.modules.agents.tool_results import ControlledToolError
from yuxi.modules.identity.services.public_auth import require_live_takeover_actor
from yuxi.shared.errors import DomainError


class TakeoverInput(BaseModel):
    """模型只填写用户需要完成的操作，所有身份来自运行上下文。"""

    model_config = ConfigDict(str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=400, description="用简短自然语言说明需要用户在浏览器中完成的操作")


@tool(
    args_schema=TakeoverInput,
    description=(
        "当当前用户的 Cube 浏览器需要用户登录、填写敏感资料或手动操作时调用。"
        "调用返回一次性接管链接，把链接原样发给用户并停止操作浏览器；"
        "用户完成操作并交还后，等用户回复再继续。"
        "此调用单独执行，不可与其他工具并行。"
    ),
)
async def request_browser_takeover(reason: str, runtime: ToolRuntime) -> dict:
    """入口身份由运行上下文固定，接管链接只交给发起任务的身份。"""
    scope = runtime.context.actor_scope
    if scope is None:
        raise ControlledToolError("浏览器接管需要已认证的用户")
    if scope.app_id is not None and scope.api_key_id is None:
        raise ControlledToolError("浏览器接管需要有效的 APP 身份")
    try:
        get_public_url()
    except ValueError as exc:
        raise ControlledToolError("浏览器接管需要配置 YUXI_PUBLIC_URL") from exc
    try:
        async with pg_manager.get_async_session_context() as db:
            await require_live_takeover_actor(db, uid=scope.uid, app_id=scope.app_id, api_key_id=scope.api_key_id)
        identity = await require_started_browser(scope.uid)
        run_id = runtime.context.run_id
        if not run_id:
            raise ControlledToolError("浏览器接管需要持久执行身份")
        async with pg_manager.get_async_session_context() as db:
            run = await AgentRunRepository(db).get_run(run_id)
        if run is None:
            raise ControlledToolError("浏览器接管需要当前执行")
        return await publish_takeover(
            scope, runtime.context.thread_id, run.turn_id, run_id, reason, describe_browser(identity, scope.api_key_id)
        )
    except DomainError as exc:
        raise ControlledToolError(exc.message) from exc
