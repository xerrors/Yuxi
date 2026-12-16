"""原生沙盒浏览器内部接口。只有 Runner 可连接 CubeProxy 和来宾私有服务。"""

import asyncio
from contextlib import suppress
from typing import Annotated

from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState
from websockets.exceptions import WebSocketException

from yuxi.modules.sandbox.cube.browser_viewer import CubeBrowser, authenticate_viewer
from yuxi.modules.sandbox.viewer import ConnectionState, connect_viewer, relay
from yuxi.shared.errors import DomainError, StateConflictError, UpstreamError

router = APIRouter(prefix="/v1/browser-viewer")
_ACTIVITY_SECONDS = 4
UserId = Annotated[str, Query(min_length=1, max_length=128)]


class ViewerUser(BaseModel):
    """仅接收 API 已认证的用户标识，禁止外部指定来宾地址。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    uid: str = Field(min_length=1, max_length=128)


@router.get("")
def status(request: Request, uid: UserId) -> dict:
    """只读状态，既不创建也不唤醒沙盒。"""
    try:
        return CubeBrowser.current(request.app.state.provider, uid).runtime("status")
    except StateConflictError as exc:
        if exc.code == "browser_view_not_ready":
            return {"status": "stopped"}
        if exc.code == "browser_view_requires_cube":
            return {"status": "unsupported"}
        return {"status": "unavailable"}
    except UpstreamError:
        return {"status": "unavailable"}


@router.post("/start")
def start(request: Request, body: ViewerUser) -> dict:
    """在已显式启动的个人沙盒中启动或复用浏览器。"""
    return CubeBrowser.current(request.app.state.provider, body.uid).runtime("start")


async def _maintain(browser: CubeBrowser) -> None:
    """WebSocket 自行检测失联，每轮只原子刷新一次原 VM。"""
    while True:
        await asyncio.sleep(_ACTIVITY_SECONDS)
        async with asyncio.timeout(5):
            await asyncio.to_thread(browser.touch)


@router.websocket("/view")
async def stream(websocket: WebSocket, uid: UserId, takeover: str | None = Query(default=None, pattern="^[a-f0-9]{64}$")) -> None:
    """模式只在握手时决定，显示就绪且代次仍一致才发布连接。"""
    await websocket.accept()
    streaming = False
    code = 1011
    try:
        async with asyncio.timeout(12):
            browser = await asyncio.to_thread(CubeBrowser.current, websocket.app.state.provider, uid)
            if takeover is not None and takeover != browser.identity:
                raise StateConflictError("原浏览器已更换", code="browser_view_changed")
            uri, headers, key = await asyncio.to_thread(browser.endpoint)
        async with connect_viewer(uri, None, headers) as upstream:
            async with asyncio.timeout(6):
                await authenticate_viewer(upstream, key, takeover is not None)
                banner = await upstream.recv()
                if not isinstance(banner, bytes) or not banner:
                    raise ValueError
                await asyncio.to_thread(browser.touch)
                state = ConnectionState(identity=browser.identity, input_enabled=takeover is not None)
                await websocket.send_json(state.model_dump())
                await websocket.send_bytes(banner)
                streaming = True
            code = await relay(websocket, upstream, lambda: _maintain(browser))
    except WebSocketDisconnect:
        return
    except (DomainError, OSError, ValueError, WebSocketException, TimeoutError) as exc:
        if not streaming:
            # 无监听或显示服务启动失败时，让用户显式启动或修复，不在重连时唤醒 VM。
            reason = exc.code if isinstance(exc, DomainError) else "browser_view_not_ready"
            with suppress(WebSocketDisconnect):
                await websocket.send_json({"error": {"code": reason}})
    finally:
        if websocket.application_state == WebSocketState.CONNECTED:
            with suppress(WebSocketDisconnect):
                await websocket.close(code=code)
