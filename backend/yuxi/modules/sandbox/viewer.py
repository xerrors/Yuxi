"""沙盒浏览器连接协议。每次握手从只读开始，连接仅代表本窗口的键鼠权限。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect

FRAME_LIMIT = 65536
# websockets 调试日志会记录私有握手头和画面内容。
_WIRE_LOGGER = logging.Logger(__name__ + ".wire")
_WIRE_LOGGER.disabled = True


def connect_viewer(uri: str, token: str, headers: dict[str, str] | None = None) -> connect:
    """两段内部观看连接使用相同的传输限制，调用方分别提供本段凭据。"""
    return connect(
        uri,
        # 显式固定主机，禁止 websockets 将 CubeProxy 私有路由头转发到跨来源重定向目标。
        host=urlsplit(uri).hostname,
        additional_headers={**(headers or {}), "Authorization": f"Bearer {token}"},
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
    """只允许切换当前连接的输入，不让客户端选择沙盒目标。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    connection_id: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.-]+$")
    input_enabled: bool


async def relay(websocket: WebSocket, upstream: ClientConnection, maintain: Callable[[], Awaitable[None]]) -> None:
    """握手结束后仅透传有界二进制帧。任一方向断开或授权失效就终止整条链路。"""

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
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
