"""向当前对话交付有序文本、已有文件或公网媒体的通用工具。"""

from typing import Annotated, Literal
from urllib.parse import unquote, urlsplit

from langchain_core.tools import tool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field, field_validator

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.deliveries import validate_remote_media_url
from yuxi.modules.agents.services.artifacts import describe_run_artifact
from yuxi.modules.channels.registry import DeliveryChannel


class TextPart(BaseModel):
    """一段 Markdown 文本。"""

    model_config = ConfigDict(extra="forbid")
    type: Literal["text"]
    text: Annotated[str, Field(min_length=1, max_length=32000)]


class FilePart(BaseModel):
    """一个已有文件及其展示类型。"""

    model_config = ConfigDict(extra="forbid")
    type: Literal["image", "file", "audio", "video"]
    path: Annotated[str, Field(min_length=1, max_length=2048)]


class RemoteMediaPart(BaseModel):
    """由浏览器直接加载的公开图片、音频或视频。"""

    model_config = ConfigDict(extra="forbid")
    type: Literal["image", "audio", "video"]
    url: Annotated[str, Field(min_length=1, max_length=8192)]

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """只接收可供浏览器加载的媒体链接。"""
        return validate_remote_media_url(value)


@tool
async def send(
    content: Annotated[str, Field(max_length=32000)] = "",
    parts: Annotated[list[TextPart | FilePart | RemoteMediaPart], Field(max_length=16)] = [],
    channel: DeliveryChannel | None = None,
    runtime: ToolRuntime = None,
) -> dict:
    """向当前用户发送文字、图片、文件、音频或视频，可仅发送附件。

    纯文字填 content。图文或附件按展示顺序填 parts，同时提供 content 时先显示该文字。
    例如 parts=[{"type":"image","path":"/home/user/workspace/chart.png"},{"type":"text","text":"图表说明"}]。
    用 file 交付原文件，用 image、audio、video 展示媒体。本地附件合计最多 100 MiB。
    path 填当前用户工作区或已授权 Skill 中真实可读的运行时绝对路径，不填宿主路径或 URL。
    公开媒体可直接用 {"type":"image","url":"https://example.com/photo.jpg"}，无需下载。
    url 仅用于图片、音频和视频，必须是已核实、无需登录的 HTTP/HTTPS 媒体直链，不能用详情页。path 和 url 二选一。
    channel 省略时沿本人请求来源或已授权的回报渠道发送，无来源时只发网页。
    web 只显示在当前网页对话。仅主会话可用 feishu 发给本人已配对的飞书私聊。
    飞书只接收文字，附件在主对话查看。外发成功以渠道回执为准。在主会话可用 list_message_channels 查询已配对渠道。
    """
    if not content.strip() and not parts:
        raise ValueError("用户消息不能为空")
    context = getattr(runtime, "context", None)
    trusted = all(getattr(context, field, None) for field in ("uid", "thread_id", "run_id"))
    if channel is not None and not trusted:
        raise ValueError("指定发送渠道缺少可信运行身份")
    route = {"channel": channel} if channel is not None else {}
    if not parts:
        return {"content": content, **route}
    resolved = [{"type": "text", "text": content}] if content.strip() else []
    remaining = 100 * 1024 * 1024
    for part in parts:
        if isinstance(part, TextPart):
            if not part.text.strip():
                raise ValueError("用户消息文本不能为空")
            resolved.append(part.model_dump())
            continue
        if isinstance(part, RemoteMediaPart):
            name = (
                unquote(urlsplit(part.url).path.rsplit("/", 1)[-1]).strip()
                or {"image": "图片", "audio": "音频", "video": "视频"}[part.type]
            )
            resolved.append({"type": part.type, "url": part.url, "name": name})
            continue
        if not trusted:
            raise ValueError("发送文件缺少可信运行身份")
        async with pg_manager.get_async_session_context() as db:
            descriptor = await describe_run_artifact(
                thread_id=context.thread_id,
                current_uid=context.uid,
                run_id=context.run_id,
                db=db,
                path=part.path,
                max_bytes=remaining,
                kind=part.type,
            )
        remaining -= descriptor["size"]
        resolved.append({"type": part.type, **descriptor})
    return {
        "content": "\n\n".join(part["text"] for part in resolved if part["type"] == "text"),
        "parts": resolved,
        **route,
    }
