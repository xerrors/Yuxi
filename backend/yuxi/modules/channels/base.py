"""消息渠道只处理平台协议与适配器行为。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DirectMessage:
    """由已认证连接提供的用户私聊，不允许客户端指定 Yuxi 用户。"""

    peer: str
    conversation: str
    message_id: str
    text: str


class ChannelAdapter(Protocol):
    """每个适配器声明账号类型并实现凭据校验、接收、原消息回复和主动发送。"""

    key: str
    name: str
    text_limit: int

    async def verify(self, account: str, secret: str) -> None:
        """校验机器人凭据，失败抛出异常。"""
        ...

    async def listen(
        self, account: str, secret: str, ready: Callable[[], Awaitable[None]], receive: Callable[[DirectMessage], Awaitable[None]]
    ) -> None:
        """建立连接。仅在 receive 成功返回后确认事件，断开时退出。"""
        ...

    async def reply(self, account: str, secret: str, message_id: str, body: str, dedup_key: str) -> None:
        """使用绑定身份回复原消息，重试沿用幂等键。"""
        ...

    async def send(self, account: str, secret: str, peer: str, body: str, dedup_key: str) -> None:
        """使用绑定身份主动发送到配对用户的私聊，重试沿用幂等键。"""
        ...
