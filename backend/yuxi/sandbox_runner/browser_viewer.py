"""原生沙盒浏览器内部接口。只有 Runner 可连接 CubeProxy 和来宾私有服务。"""

import asyncio
from contextlib import suppress
from typing import Annotated

from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState
from websockets.exceptions import WebSocketException

from yuxi.modules.sandbox.cube.browser_viewer import CubeBrowser
from yuxi.modules.sandbox.viewer import ConnectionState, connect_viewer, relay
from yuxi.shared.errors import DomainError, StateConflictError, UpstreamError

router = APIRouter(prefix="/v1/browser-viewer")
_HEARTBEAT_SECONDS = 4
UserId = Annotated[str, Query(min_length=1, max_length=128)]


class ViewerUser(BaseModel):
    """仅接收 API 已认证的用户标识，禁止外部指定来宾地址。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    uid: str = Field(min_length=1, max_length=128)


class ViewerControl(ViewerUser, ConnectionState):
    """每次操作同时校验本人、原 VM 和已连接的来宾窗口。"""


@router.get("")
def status(request: Request, uid: UserId) -> dict:
    """只读状态，既不创建也不唤醒沙盒。"""
    try:
        return CubeBrowser.current(request.app.state.provider, uid).runtime("status")
    except StateConflictError as exc:
        if exc.code == "browser_view_not_ready":
            return {"status": "stopped"}
        if exc.code in {"browser_view_requires_cube", "browser_view_upgrade_required"}:
            return {"status": "unsupported"}
        return {"status": "unavailable"}
    except UpstreamError:
        return {"status": "unavailable"}


@router.post("/start")
def start(request: Request, body: ViewerUser) -> dict:
    """在已显式启动的个人沙盒中启动或复用浏览器。"""
    return CubeBrowser.current(request.app.state.provider, body.uid).runtime("start")


@router.post("/control")
def control(request: Request, body: ViewerControl) -> dict:
    """切换当前连接的输入，不改变浏览器进程或其他程序的状态。"""
    browser = CubeBrowser.current(request.app.state.provider, body.uid)
    view = browser.view("takeover" if body.input_enabled else "release", body.connection_id)
    if view.input_enabled != body.input_enabled:
        raise UpstreamError("未确认浏览器输入状态", code="browser_view_unavailable")
    return browser.public_state(view)


async def _heartbeat(browser: CubeBrowser, connection_id: str) -> None:
    """来宾租约为 15 秒。仅短时传输故障允许重试一次，实例或身份变化立即断流。"""
    retry = False
    while True:
        await asyncio.sleep(1 if retry else _HEARTBEAT_SECONDS)
        try:
            async with asyncio.timeout(4):
                await asyncio.to_thread(browser.view, "heartbeat", connection_id)
            retry = False
        except (TimeoutError, UpstreamError):
            if retry:
                raise
            retry = True


@router.websocket("/view")
async def stream(websocket: WebSocket, uid: UserId) -> None:
    """首帧仅发布公开连接状态，后续只中转有界的二进制 RFB 帧。"""
    await websocket.accept()
    streaming = False
    connection_id = None
    try:
        async with asyncio.timeout(12):
            browser = await asyncio.to_thread(CubeBrowser.current, websocket.app.state.provider, uid)
            view = await asyncio.to_thread(browser.view, "connect")
            connection_id = browser.public_state(view)["connection_id"]
            uri, headers = await asyncio.to_thread(browser.endpoint)
        async with connect_viewer(uri, view.token, headers) as upstream:
            # 在发布第一帧前复核整个握手期间是否已重建、暂停或被另一窗口替换。
            async with asyncio.timeout(5):
                current = await asyncio.to_thread(browser.view, "heartbeat", connection_id)
            await websocket.send_json(browser.public_state(current))
            streaming = True
            await relay(websocket, upstream, lambda: _heartbeat(browser, connection_id))
    except WebSocketDisconnect:
        return
    except (DomainError, OSError, ValueError, WebSocketException, TimeoutError) as exc:
        if not streaming:
            error = exc if isinstance(exc, DomainError) else UpstreamError("浏览器连接失败", code="browser_view_unavailable")
            with suppress(WebSocketDisconnect):
                await websocket.send_json({"error": {"code": error.code, "message": error.message}})
    finally:
        if websocket.application_state == WebSocketState.CONNECTED:
            with suppress(WebSocketDisconnect):
                await websocket.close()
        if connection_id:
            # 断开先撤销输入。来宾也会在 WS 断流或心跳过期时释放按下状态。
            with suppress(DomainError, TimeoutError):
                async with asyncio.timeout(4):
                    await asyncio.to_thread(browser.view, "disconnect", connection_id)
