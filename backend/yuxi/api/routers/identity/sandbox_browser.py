"""本人沙盒浏览器的 Web 入口。登录凭据仅在握手首帧传递。"""

import asyncio
import json
from contextlib import suppress

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState
from websockets.exceptions import WebSocketException

from yuxi.api.cors import parse_cors_origins
from yuxi.api.dependencies.auth import get_current_user, get_required_user, require_product_user
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.identity.models import User
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.viewer import BrowserStatus, ConnectionState, relay
from yuxi.shared.errors import DomainError

router = APIRouter(prefix="/user/sandbox/browser", tags=["user"])
RECHECK_SECONDS = 5
_VIEW_ERRORS = {
    "browser_view_not_ready": "请先启动沙盒浏览器",
    "browser_view_upgrade_required": "当前沙盒需要升级浏览器组件，请联系管理员",
    "browser_view_requires_cube": "当前沙盒不支持浏览器画面",
    "browser_view_changed": "浏览器已更换，请重新连接",
    "browser_view_unavailable": "浏览器画面暂不可用，请稍后重试",
}


class ViewerLogin(BaseModel):
    """客户端握手仅携带产品登录令牌。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    token: str = Field(min_length=1, repr=False)


@router.get("")
async def browser_status(user: User = Depends(require_product_user)) -> BrowserStatus:
    """查询本人浏览器，不唤醒沙盒。"""
    return await SandboxClient().viewer_status(str(user.uid))


@router.post("/start")
async def start_browser(user: User = Depends(require_product_user)) -> BrowserStatus:
    """启动或恢复本人的沙盒浏览器。"""
    return await SandboxClient().start_viewer_browser(str(user.uid))


@router.post("/control")
async def set_input(state: ConnectionState, user: User = Depends(require_product_user)) -> ConnectionState:
    """切换当前观看连接的键鼠权限。"""
    return await SandboxClient().set_viewer_input(str(user.uid), state)


def _allowed_origin(websocket: WebSocket) -> bool:
    """仅信任部署明确配置的来源，不使用请求 Host 或通配符推断。"""
    origins = websocket.headers.getlist("origin")
    if len(origins) != 1 or origins[0] in {"null", "*"}:
        return False
    allowed = set(parse_cors_origins())
    with suppress(ValueError):
        allowed.add(get_public_url())
    return origins[0] in allowed


async def _authenticate(websocket: WebSocket, token: str) -> str:
    """每次复核使用新事务，长连接不占用数据库连接。"""
    async with pg_manager.get_async_session_context() as db:
        user = await get_current_user(request=websocket, authorization="Bearer " + token, db=db)
        user = await get_required_user(user=user)
        user = await require_product_user(request=websocket, user=user)
        return str(user.uid)


async def _login(websocket: WebSocket) -> tuple[str, str]:
    """只接收有界的登录首帧，不能附加目标沙盒或用户身份。"""
    frame = await websocket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame["code"])
    raw = frame.get("text")
    if not raw or len(raw) > 8192:
        raise ValueError
    token = ViewerLogin.model_validate_json(raw).token
    return token, await _authenticate(websocket, token)


async def _send_error(websocket: WebSocket, code: str) -> None:
    """只向客户端发送已知错误，不回显内部端点或来宾原文。"""
    if not isinstance(code, str) or code not in _VIEW_ERRORS:
        code = "browser_view_unavailable"
    await websocket.send_json({"error": {"code": code, "message": _VIEW_ERRORS[code]}})


@router.websocket("/view")
async def view_browser(websocket: WebSocket) -> None:
    """仅向已登录的本人转发画面，登录失效后关闭上下游连接。"""
    if websocket.scope["query_string"] or not _allowed_origin(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    streaming = False
    code = 1008
    try:
        async with asyncio.timeout(5):
            token, uid = await _login(websocket)

        async def recheck():
            async with asyncio.timeout(5):
                if await _authenticate(websocket, token) != uid:
                    raise HTTPException(status_code=403)

        async def maintain():
            while True:
                await asyncio.sleep(RECHECK_SECONDS)
                await recheck()

        async with SandboxClient().open_viewer(uid) as upstream:
            async with asyncio.timeout(25):
                raw = await upstream.recv()
                if not isinstance(raw, str):
                    raise ValueError
                ready = json.loads(raw)
                if isinstance(ready, dict) and isinstance(ready.get("error"), dict):
                    await _send_error(websocket, ready["error"].get("code"))
                    return
                state = ConnectionState.model_validate(ready)
                if state.input_enabled:
                    raise ValueError
                await recheck()
                await websocket.send_json(state.model_dump())
                streaming = True
            await relay(websocket, upstream, maintain)
            code = 1000
    except WebSocketDisconnect:
        return
    except (HTTPException, ValueError):
        code = 1008
    except (TimeoutError, OSError, WebSocketException, DomainError):
        code = 1011
        if not streaming:
            with suppress(WebSocketDisconnect):
                await _send_error(websocket, "browser_view_unavailable")
    finally:
        if websocket.application_state == WebSocketState.CONNECTED:
            with suppress(WebSocketDisconnect):
                await websocket.close(code=code)
