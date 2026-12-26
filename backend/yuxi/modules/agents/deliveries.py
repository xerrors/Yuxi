"""助理公开交付正文和媒体的读取协议。"""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl

from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES

if TYPE_CHECKING:
    from yuxi.modules.channels.models import ChannelDelivery

# 旧名称仅用于读取已发布的历史记录，不注册为可调用工具。
SEND_TOOL_NAMES = ("send", "send_to_user")
_LOCAL_MEDIA = ("image", "file", "audio", "video")
_REMOTE_MEDIA = ("image", "audio", "video")


def source_channel(source: str | None, channel: str | None) -> str:
    """将持久来源转换为可展示的渠道，不包含外部人员或会话身份。"""
    if source in DIRECT_INPUT_SOURCES:
        if source == "assistant_channel" and channel:
            from yuxi.modules.channels.registry import is_delivery_channel

            if is_delivery_channel(channel):
                return channel
        return "api" if channel == "api" else "web"
    return "background" if source else "web"


def serialize_delivery(delivery: ChannelDelivery) -> dict:
    """只返回消息方向与用户可见状态。"""
    return {
        "source": delivery.source,
        "target": delivery.target,
        "status": delivery.status,
        "error": delivery.error,
    }


def read_published_delivery(value, *, tool_name: str = "send") -> dict | None:
    """从公开工具输出恢复成功交付，正文与产物索引共用校验。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or value.get("status") in ("failed", "error"):
        return None
    parts = value.get("parts")
    if parts is not None and (not isinstance(parts, list) or not all(_is_message_part(part) for part in parts)):
        return None
    if tool_name == "create_session":
        session_id = value.get("session_id")
        return value if isinstance(session_id, str) and session_id.strip() else None
    if isinstance(parts, list) and parts:
        return value
    content = value.get("content")
    return value if isinstance(content, str) and content.strip() else None


def _is_message_part(part) -> bool:
    """与主聊天一致：文本、本地工作区媒体或明确的 HTTP 媒体。"""
    if not isinstance(part, dict):
        return False
    if part.get("type") == "text":
        return isinstance(part.get("text"), str) and bool(part["text"].strip())
    if _is_remote_media(part):
        return True
    size = part.get("size")
    try:
        valid_size = type(size) in (int, float) and size >= 0 and math.isfinite(size)
    except OverflowError:
        # JSON 整数可以超出浏览器 Number 可表示的范围。
        return False
    return (
        valid_size
        and "url" not in part
        and part.get("type") in _LOCAL_MEDIA
        and isinstance(part.get("path"), str)
        and part["path"].startswith("/home/user/")
        and isinstance(part.get("name"), str)
        and bool(part["name"])
        and isinstance(part.get("mime_type"), str)
    )


def _is_remote_media(part: dict) -> bool:
    """公网媒体只接受没有用户信息的 HTTP/HTTPS 地址。"""
    url = part.get("url")
    name = part.get("name")
    if part.get("type") not in _REMOTE_MEDIA or "path" in part:
        return False
    if not isinstance(name, str) or not name.strip() or not isinstance(url, str) or not url or len(url) > 8192:
        return False
    try:
        validate_remote_media_url(url)
    except ValueError:
        return False
    return True


def validate_remote_media_url(value: str) -> str:
    """按浏览器 URL 规则校验媒体地址，原样保留路径、签名参数与片段。"""
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise ValueError("媒体地址必须为不含账号密码的 HTTP/HTTPS 地址")
    _ = parsed.port
    AnyHttpUrl(value)
    return value
