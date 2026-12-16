"""沙盒浏览器连接协议。连接期间权限固定，切换模式重新握手。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from yuxi.modules.sandbox.browser import BrowserIdentity

FRAME_LIMIT = 65536
IDLE_CLOSE = 4001
# websockets 调试日志会记录私有握手头和画面内容。
_WIRE_LOGGER = logging.Logger(__name__ + ".wire")
_WIRE_LOGGER.disabled = True


def connect_viewer(uri: str, token: str | None, headers: dict[str, str] | None = None) -> connect:
    """两段内部观看连接使用相同的传输限制，调用方分别提供本段凭据。"""
    return connect(
        uri,
        # 显式固定主机，禁止 websockets 将 CubeProxy 私有路由头转发到跨来源重定向目标。
        host=urlsplit(uri).hostname,
        additional_headers={**(headers or {}), **({"Authorization": f"Bearer {token}"} if token else {})},
        ping_interval=5,
        ping_timeout=6,
        proxy=None,
        compression=None,
        open_timeout=5,
        close_timeout=1,
        max_size=FRAME_LIMIT,
        max_queue=4,
        logger=_WIRE_LOGGER,
    )


class BrowserStatus(BaseModel):
    """浏览器可用性与观看连接相互独立。"""

    model_config = ConfigDict(extra="forbid")
    status: Literal["ready", "stopped", "unsupported", "unavailable"]


class ConnectionState(BaseModel):
    """可操作连接必须仍属于用户刚才观看的原 VM。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    identity: BrowserIdentity
    input_enabled: bool


async def relay(websocket: WebSocket, upstream: ClientConnection, maintain: Callable[[], Awaitable[None]]) -> int:
    """只转发有界二进制帧。任一方向断开或授权失效就终止整条链路。"""

    async def send_input():
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message["code"])
            data = message.get("bytes")
            if not isinstance(data, bytes) or len(data) > FRAME_LIMIT:
                raise ValueError("无效的浏览器输入帧")
            await upstream.send(data)

    async def send_display():
        async for data in upstream:
            if not isinstance(data, bytes) or len(data) > FRAME_LIMIT:
                raise ValueError("无效的浏览器画面帧")
            await websocket.send_bytes(data)

    tasks = [asyncio.create_task(job()) for job in (send_input, send_display, maintain)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        return 1000
    except ConnectionClosed as exc:
        if exc.rcvd and exc.rcvd.code == IDLE_CLOSE:
            return IDLE_CLOSE
        raise
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
