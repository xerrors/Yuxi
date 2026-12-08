"""设备产品入口；身份与实例管理权限由后端依赖确定。"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState

from yuxi.api.cors import parse_cors_origins
from yuxi.api.dependencies.auth import get_current_user, get_required_user, require_product_user
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.agents.services.sandbox_browser import (
    BrowserViewState,
    CubeBrowserStatus,
    browser_status,
    control_browser_view,
    start_browser,
    stream_browser_view,
)
from yuxi.modules.extensions.plugins.abridge.managed_browser import (
    PersonalBrowserStatus,
    personal_browser_status,
    provision_personal_browser,
)
from yuxi.modules.extensions.plugins.abridge.service import personal_devices
from yuxi.modules.extensions.plugins.abridge.takeover import (
    TakeoverTarget,
    authorize_takeover_viewer,
    bind_takeover_connection,
    complete_takeover,
    control_takeover,
    get_takeover_viewer,
    redeem_takeover,
)
from yuxi.modules.identity.models import User
from yuxi.shared.errors import DomainError, PermissionDeniedError, StateConflictError, UpstreamError

devices = APIRouter(prefix="/devices", tags=["devices"])

_TAKEOVER_PATH = "/browser-takeover/{turn_id}/{waitpoint_id}"
_TAKEOVER_ID = Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")]


@devices.get("")
async def list_devices(user=Depends(get_required_user)):
    """返回当前用户获得平台授权的设备。"""
    return await personal_devices(user.uid)


@devices.get("/sandbox-browser", response_model=PersonalBrowserStatus)
async def get_sandbox_browser(user: User = Depends(require_product_user)) -> PersonalBrowserStatus:
    """读取本人沙盒浏览器的连接状态。"""
    return await personal_browser_status(str(user.uid))


@devices.post("/sandbox-browser", response_model=PersonalBrowserStatus)
async def connect_sandbox_browser(response: Response, user: User = Depends(require_product_user)) -> PersonalBrowserStatus:
    """首次连接可创建本人 Cube，之后复用原实例。"""
    result = await provision_personal_browser(str(user.uid))
    if result.status == "connecting":
        response.status_code = 202
    return result


@devices.get("/cube-browser", response_model=CubeBrowserStatus)
async def get_cube_browser(user: User = Depends(require_product_user)) -> CubeBrowserStatus:
    """读取本人 Cube 的原生 Chromium 状态。"""
    return await browser_status(str(user.uid))


@devices.post("/cube-browser", response_model=CubeBrowserStatus)
async def start_cube_browser(user: User = Depends(require_product_user)) -> CubeBrowserStatus:
    """显式启动本人 Cube 里的窗口。"""
    return await start_browser(str(user.uid))


class BrowserViewControl(BaseModel):
    """仅允许客户端指定已有 guest 连接及控制动作。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    instance_id: str = Field(min_length=1, max_length=160)
    connection_id: str = Field(min_length=1, max_length=160)
    action: Literal["status", "takeover", "release"]


@devices.post("/cube-browser/control", response_model=BrowserViewState)
async def sandbox_browser_control(body: BrowserViewControl, user: User = Depends(require_product_user)) -> BrowserViewState:
    """产品 JWT 重新授权后操作本人已经打开的浏览器连接。"""
    try:
        return await control_browser_view(str(user.uid), body.instance_id, body.connection_id, body.action)
    except UpstreamError as exc:
        raise HTTPException(503, detail={"code": exc.code, "message": exc.message}) from None


class TakeoverRedemption(BaseModel):
    """票据和浏览器在首次 POST 前生成的回复重试证明。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    ticket: str = Field(pattern=r"^[a-f0-9]{64}$")
    viewer_token: str = Field(pattern=r"^[a-f0-9]{64}$")


@devices.post(_TAKEOVER_PATH + "/redeem", status_code=204)
async def redeem_app_browser_takeover(turn_id: _TAKEOVER_ID, waitpoint_id: _TAKEOVER_ID, body: TakeoverRedemption) -> Response:
    """原子兑换 APP 确认过的单次浏览器链接。"""
    await redeem_takeover(TakeoverTarget(turn_id, waitpoint_id), body.ticket, body.viewer_token)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@devices.post(_TAKEOVER_PATH + "/control", response_model=BrowserViewState)
async def control_app_browser_takeover(
    turn_id: _TAKEOVER_ID,
    waitpoint_id: _TAKEOVER_ID,
    body: BrowserViewControl,
    authorization: Annotated[str | None, Header()] = None,
) -> BrowserViewState:
    """仅操作本次兑换产生的观看连接。"""
    try:
        return await control_takeover(
            TakeoverTarget(turn_id, waitpoint_id), _takeover_token(authorization), body.instance_id, body.connection_id, body.action
        )
    except UpstreamError as exc:
        raise HTTPException(503, detail={"code": exc.code, "message": exc.message}) from None


@devices.post(_TAKEOVER_PATH + "/complete", status_code=204)
async def complete_app_browser_takeover(
    turn_id: _TAKEOVER_ID, waitpoint_id: _TAKEOVER_ID, authorization: Annotated[str | None, Header()] = None
) -> Response:
    """复用原会话确认已经交还的任务恢复结果。"""
    await complete_takeover(TakeoverTarget(turn_id, waitpoint_id), _takeover_token(authorization))
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


def _takeover_token(authorization: str | None) -> str:
    """从接管页的 Bearer 请求头读取当前浏览器证明。"""
    if authorization is None or not authorization.startswith("Bearer ") or len(authorization) != 71:
        raise PermissionDeniedError("浏览器接管会话无效")
    return authorization[7:]


@devices.websocket(_TAKEOVER_PATH + "/view")
async def app_browser_takeover_view(websocket: WebSocket, turn_id: _TAKEOVER_ID, waitpoint_id: _TAKEOVER_ID) -> None:
    """使用已兑换的会话证明观看对应 APP 的托管浏览器。"""
    target = TakeoverTarget(turn_id, waitpoint_id)

    async def stream(token, ready, receive, send):
        """只有已确认连接才允许画面和输入通过。"""
        viewer = await get_takeover_viewer(target, token)
        if viewer.browser["phase"] == "returned":
            raise StateConflictError("控制权已经交还")
        connection = None

        async def authenticate() -> str:
            """续租时确认当前 APP 和同一条观看连接。"""
            current = await get_takeover_viewer(target, token, connection=connection)
            return current.scope.uid

        async def authorize(uid):
            """使用等待点保存的 APP 归属核对 Cube。"""
            return await authorize_takeover_viewer(viewer, uid)

        async def publish(data: dict) -> None:
            """先绑定控制目标，再把 ready 帧交给 noVNC。"""
            nonlocal connection
            connection = BrowserViewState.model_validate(data)
            await bind_takeover_connection(viewer, connection)
            await ready(data)

        await stream_browser_view(
            viewer.scope.uid, reauthenticate=authenticate, ready=publish, receive=receive, send=send, authorize=authorize
        )

    await _serve_browser_socket(websocket, stream)


@devices.websocket("/cube-browser/view")
async def sandbox_browser_view(websocket: WebSocket) -> None:
    """以产品 JWT 认证本人浏览器的观看请求。"""

    async def stream(token, ready, receive, send):
        """产品入口沿用现有身份校验。"""

        async def authenticate() -> str:
            """每次使用新数据库会话核对 JWT。"""
            async with pg_manager.get_async_session_context() as db:
                user = await get_current_user(request=websocket, authorization="Bearer " + token, db=db)
                user = await get_required_user(user=user)
                user = await require_product_user(request=websocket, user=user)
                return str(user.uid)

        uid = await authenticate()
        await stream_browser_view(uid, reauthenticate=authenticate, ready=ready, receive=receive, send=send)

    await _serve_browser_socket(websocket, stream)


async def _serve_browser_socket(websocket: WebSocket, stream: Callable[..., Awaitable[None]]) -> None:
    """两个入口共用 Origin、首帧凭据、二进制转发及关闭协议。"""
    if websocket.query_params or not _browser_view_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    streaming = False
    try:
        async with asyncio.timeout(5):
            message = await websocket.receive_text()
        if len(message) > 8192:
            raise ValueError
        payload = json.loads(message)
        if not isinstance(payload, dict) or set(payload) != {"token"} or not isinstance(payload["token"], str) or not payload["token"]:
            raise ValueError
        token = payload["token"]

        async def receive() -> bytes:
            """拒绝认证后的文本帧，保持浏览器与 RFB 之间的二进制协议。"""
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message.get("code", 1000))
            if message.get("bytes") is None:
                raise ValueError
            return message["bytes"]

        async def ready(state: dict) -> None:
            """ready 后套接字归 noVNC，后续只发二进制或关闭帧。"""
            nonlocal streaming
            await websocket.send_json(state)
            streaming = True

        await stream(token, ready, receive, websocket.send_bytes)
    except WebSocketDisconnect:
        return
    except HTTPException:
        await websocket.close(code=1008, reason="登录凭据无效或无权访问")
    except (ValueError, KeyError):
        await websocket.close(code=1008, reason="浏览器查看协议无效")
    except DomainError as exc:
        if isinstance(exc, PermissionDeniedError):
            status = 403
        elif isinstance(exc, StateConflictError):
            status = 409
        else:
            status = 503
        if not streaming:
            await websocket.send_json({"error": {"status": status, "code": exc.code, "message": exc.message}})
        reason = exc.message.encode("utf-8")[:120].decode("utf-8", errors="ignore")
        await websocket.close(code=1008 if status != 503 else 1011, reason=reason)
    except TimeoutError:
        await websocket.close(code=1008, reason="浏览器查看认证或连接超时")
    finally:
        if websocket.application_state == WebSocketState.CONNECTED:
            with suppress(WebSocketDisconnect):
                await websocket.close()


def _browser_view_origin_allowed(websocket: WebSocket) -> bool:
    """来源仅对照部署信任根；伪造 Host 或转发头不能扩大允许范围。"""
    origins = websocket.headers.getlist("origin")
    if len(origins) != 1 or origins[0] in {"null", "*"}:
        return False
    allowed = set(parse_cors_origins())
    try:
        allowed.add(get_public_url())
    except ValueError:
        pass
    # 通配来源与 HTTP CORS 一致放行；握手凭据只在首帧 JWT，不依赖浏览器自动携带的 Cookie。
    return "*" in allowed or origins[0] in allowed
