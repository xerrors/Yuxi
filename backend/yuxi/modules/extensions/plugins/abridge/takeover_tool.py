"""为 APP 托管浏览器建立需要人工接管的等待点。"""

from langchain.tools import tool
from langchain_core.tools import ToolException
from langgraph.prebuilt.tool_node import ToolRuntime
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.agents.services.sandbox_browser import require_named_app_actor, require_started_browser
from yuxi.modules.extensions.plugins.abridge.takeover import describe_browser
from yuxi.shared.errors import DomainError


class TakeoverInput(BaseModel):
    """模型只填写用户需要完成的操作，所有身份来自运行上下文。"""

    model_config = ConfigDict(str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=400, description="用简短自然语言说明需要用户在浏览器中完成的操作")


@tool(
    args_schema=TakeoverInput,
    description=(
        "当 APP 的托管浏览器需要用户登录、填写敏感资料或手动操作时调用。"
        "工具会发布五分钟有效的浏览器接管链接并暂停任务，用户交还后自动恢复。"
        "此调用单独执行，不可与其他工具并行。恢复后先观察当前标签。"
    ),
)
async def request_browser_takeover(reason: str, runtime: ToolRuntime) -> dict:
    """固定当前 APP 的绑定，在用户明确交还前等待。"""
    scope = runtime.context.actor_scope
    if scope is None or scope.app_id is None or scope.api_key_id is None:
        raise ToolException("浏览器接管链接需要 APP 托管浏览器")
    try:
        get_public_url()
        async with pg_manager.get_async_session_context() as db:
            await require_named_app_actor(db, scope)
        identity = await require_started_browser(scope.uid)
    except ValueError as exc:
        raise ToolException("浏览器接管需要配置 YUXI_PUBLIC_URL") from exc
    except DomainError as exc:
        raise ToolException(exc.message) from exc
    return interrupt({"kind": "browser_takeover", "reason": reason, "browser": describe_browser(identity, scope.api_key_id)})
