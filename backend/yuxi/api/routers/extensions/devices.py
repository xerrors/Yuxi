"""设备产品入口；身份与实例管理权限由后端依赖确定。"""

import asyncio
import json
from contextlib import suppress
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState

from yuxi.api.cors import parse_cors_origins
from yuxi.api.dependencies.auth import get_current_user, get_required_user, require_product_user
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.extensions.plugins.abridge.browser_view import BrowserViewState, control_browser_view, stream_browser_view
from yuxi.modules.extensions.plugins.abridge.managed_browser import (
    PersonalBrowserStatus,
    personal_browser_status,
    provision_personal_browser,
)
from yuxi.modules.extensions.plugins.abridge.service import personal_devices
from yuxi.modules.identity.models import User
from yuxi.shared.errors import DomainError, PermissionDeniedError, StateConflictError, UpstreamError

devices = APIRouter(prefix="/devices", tags=["devices"])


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


class BrowserViewControl(BaseModel):
    """仅允许客户端指定已有 guest 连接及控制动作。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    instance_id: str = Field(min_length=1, max_length=160)
    connection_id: str = Field(min_length=1, max_length=160)
    action: Literal["status", "takeover", "release"]


@devices.post("/sandbox-browser/control", response_model=BrowserViewState)
async def sandbox_browser_control(body: BrowserViewControl, user: User = Depends(require_product_user)) -> BrowserViewState:
    """产品 JWT 重新授权后操作本人已经打开的浏览器连接。"""
    try:
        return await control_browser_view(str(user.uid), body.instance_id, body.connection_id, body.action)
    except UpstreamError as exc:
        raise HTTPException(503, detail={"code": exc.code, "message": exc.message}) from None


@devices.websocket("/sandbox-browser/view")
async def sandbox_browser_view(websocket: WebSocket) -> None:
    """JWT 只从首帧读取；完成认证后才允许二进制 RFB 转发。"""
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

        async def authenticate() -> str:
            """每次使用新数据库会话，复用 HTTP 的 JWT 撤销和产品权限判断。"""
            async with pg_manager.get_async_session_context() as db:
                user = await get_current_user(request=websocket, authorization="Bearer " + token, db=db)
                user = await get_required_user(user=user)
                user = await require_product_user(request=websocket, user=user)
                return str(user.uid)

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

        uid = await authenticate()
        await stream_browser_view(uid, reauthenticate=authenticate, ready=ready, receive=receive, send=websocket.send_bytes)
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
