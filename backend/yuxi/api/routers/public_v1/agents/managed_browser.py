"""APP 终端用户的托管浏览器入口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field

from yuxi.api.routers.public_v1.agents.auth import PublicAgentContext, require_public_context
from yuxi.api.routers.public_v1.agents.responses import PUBLIC_ERRORS
from yuxi.api.routers.public_v1.agents.schemas import PublicError
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.services.browser_takeover import TakeoverTarget, authorize_takeover
from yuxi.modules.agents.services.sandbox_browser import CubeBrowserStatus, start_browser
from yuxi.modules.extensions.plugins.abridge.managed_browser import ManagedBrowserStatus, provision_managed_browser
from yuxi.modules.identity.services.public_auth import require_live_app_actor

router = APIRouter(responses=PUBLIC_ERRORS)


class BrowserTakeoverAuthorization(BaseModel):
    """外部 APP 确认原等待点，终端身份由请求认证注入。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    waitpoint_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class BrowserTakeoverLink(BaseModel):
    """仅返回给完成终端身份确认的 APP 后端。"""

    url: str
    expires_at: int


@router.post("/sessions/{thread_id}/turns/{turn_id}/browser-takeover/authorize", response_model=BrowserTakeoverLink)
async def authorize_managed_browser_takeover(
    thread_id: str,
    turn_id: str,
    body: BrowserTakeoverAuthorization,
    response: Response,
    end_user_id: Annotated[str | None, Header(alias="X-End-User-Id", min_length=1)] = None,
    context: PublicAgentContext = Depends(require_public_context),
) -> BrowserTakeoverLink:
    """验证原 Key 与个人或具名 APP 终端身份后签发单次链接。"""
    response.headers["Cache-Control"] = "no-store"
    result = await authorize_takeover(context.scope, thread_id, TakeoverTarget(turn_id, body.waitpoint_id))
    return BrowserTakeoverLink(**result)


@router.post("/cube-browser", response_model=CubeBrowserStatus)
async def start_app_cube_browser(
    end_user_id: Annotated[str, Header(alias="X-End-User-Id", min_length=1)],
    context: PublicAgentContext = Depends(require_public_context),
) -> CubeBrowserStatus:
    """显式启动具名终端用户的原生 Chromium。"""
    async with pg_manager.get_async_session_context() as db:
        await require_live_app_actor(
            db, uid=context.scope.uid, app_id=context.scope.app_id, api_key_id=context.scope.api_key_id, named=True
        )
    return await start_browser(context.scope.uid)


@router.post(
    "/managed-browser",
    responses={
        202: {"model": ManagedBrowserStatus, "description": "浏览器正在连接"},
        502: {"model": PublicError, "description": "托管浏览器服务或 Cube 返回异常"},
        504: {"model": PublicError, "description": "等待 aBridge 响应超时"},
    },
)
async def post_managed_browser(response: Response, context: PublicAgentContext = Depends(require_public_context)) -> ManagedBrowserStatus:
    """登记、启动或查询当前有效用户的托管浏览器。"""
    result = await provision_managed_browser(context.scope)
    if result.status == "connecting":
        response.status_code = 202
    return result
