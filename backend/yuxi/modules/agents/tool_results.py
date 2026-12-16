"""从工具原始结果派生审计文本、公开内容和失败语义。"""

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import ToolMessage
from langgraph.types import Command

TOOL_FAILURE_MESSAGE = "工具执行失败"

# 工具图片落盘的协议键与模型注记前缀由公开投影 Owner 统一持有，避免双定义漂移。
SAVED_MEDIA_KEY = "yuxi_saved_media"
MEDIA_NOTE_PREFIX = "[Tool result images saved to sandbox]"


@dataclass(frozen=True, slots=True)
class ToolResult:
    """两种读模型共享执行结局，公开内容遵循 input content 协议。"""

    audit_content: str
    public_content: Any
    error: str | None


def json_safe(value: Any) -> Any:
    """把工具结果或审批参数转换成可序列化的数据。"""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(child) for key, child in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(child) for child in value]
    if hasattr(value, "model_dump"):
        return json_safe(value.model_dump())
    return str(value)


def tool_result_text(value: Any) -> str:
    """工具执行审计与 checkpoint 对账共用稳定 JSON 文本规则。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def iter_saved_image_records(message: ToolMessage) -> Iterator[tuple[int, dict[str, Any]]]:
    """只迭代仍指向原始消息中图片块的落盘记录。"""
    records = message.additional_kwargs.get(SAVED_MEDIA_KEY)
    blocks = message.content
    if not isinstance(records, list) or not isinstance(blocks, list):
        return

    for record in records:
        index = record.get("index") if isinstance(record, dict) else None
        if type(index) is not int or not 0 <= index < len(blocks):
            continue
        block = blocks[index]
        if isinstance(block, dict) and block.get("type") == "image":
            yield index, record


def media_blob_path(block: dict, artifacts_root: str) -> str | None:
    """只接受 Deep Agents 的完整内容哈希，文件路径由当前 Workdir 决定。"""
    extras = block.get("extras")
    digest = extras.get("deepagents_blob") if isinstance(extras, dict) else None
    if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
        return f"{artifacts_root}/blobs/{digest}"
    return None


def tool_image_data(block: dict) -> tuple[str, str] | None:
    """工具图片落盘和预览共用同一份 MIME 类型和 Base64 数据。"""
    source = block.get("source")
    source = source if isinstance(source, dict) else {}
    data_b64 = block.get("base64") or source.get("data")
    mime = block.get("mime_type") or block.get("mimeType") or source.get("media_type")
    if isinstance(data_b64, str) and data_b64 and isinstance(mime, str) and mime:
        return mime, data_b64
    return None


def _image_public_block(block: dict, saved: dict | None, artifact_url_factory: Callable[[str], str] | None) -> dict | None:
    """图片优先引用已落盘 artifact 的预览地址，退回内嵌 data URL。"""
    if saved and artifact_url_factory is not None:
        return {"type": "input_image", "image_url": artifact_url_factory(saved["path"])}
    image = tool_image_data(block)
    if image:
        mime, data_b64 = image
        return {"type": "input_image", "image_url": f"data:{mime};base64,{data_b64}"}
    return None


def normalize_tool_result(
    output: Any, *, message: str | None = None, artifact_url_factory: Callable[[str], str] | None = None
) -> ToolResult:
    """保留合法结构化内容，只在这里确定文本和失败原因。"""
    value = output.get("content") if isinstance(output, dict) else output
    text = tool_result_text(value)
    public = value
    if isinstance(value, list):
        if all(isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str) for part in value):
            public = [{"type": "input_text", "text": part["text"]} for part in value]
        elif not all(isinstance(part, dict) and part.get("type") in {"input_text", "input_image"} for part in value):
            public = _project_content_blocks(value, output, text, artifact_url_factory)
    elif value is not None and not isinstance(value, str):
        public = text
    failed = isinstance(output, dict) and output.get("status") == "error"
    return ToolResult(audit_content=text, public_content=public, error=str(message or text or TOOL_FAILURE_MESSAGE) if failed else None)


def _project_content_blocks(
    value: list,
    output: Any,
    text: str,
    artifact_url_factory: Callable[[str], str] | None,
) -> Any:
    """投影文字和图片。部分图片无法预览时保留同条消息中已保存的图片。"""
    saved_media = {}
    if isinstance(output, dict):
        for record in output.get("additional_kwargs", {}).get(SAVED_MEDIA_KEY, []) or []:
            if isinstance(record, dict) and isinstance(record.get("index"), int):
                saved_media[record["index"]] = record
    projected = []
    for index, part in enumerate(value):
        if not isinstance(part, dict):
            return text
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            if _is_media_note(part["text"], saved_media):
                continue
            projected.append({"type": "input_text", "text": part["text"]})
        elif part.get("type") == "image":
            block = _image_public_block(part, saved_media.get(index), artifact_url_factory)
            if block is None:
                if not saved_media:
                    return text
                block = {"type": "input_text", "text": "[图片无法预览]"}
            projected.append(block)
        else:
            return text
    return projected


def _is_media_note(note_text: str, saved_media: dict[int, dict]) -> bool:
    """只识别完整注记（前缀行 + 与保存记录一致的路径集合），不误伤业务回显文本。"""
    lines = note_text.splitlines()
    saved_paths = {record.get("path") for record in saved_media.values()}
    return len(lines) > 1 and lines[0] == MEDIA_NOTE_PREFIX and set(lines[1:]) == saved_paths


def unwrap_tool_result(output: Any, *, tool_call_id: str | None) -> Any:
    """从 Command 提取本次调用的 ToolMessage，其他结果保持原样。"""
    if not isinstance(output, Command):
        return output
    update = output.update if isinstance(output.update, dict) else {}
    for message in update.get("messages", []):
        if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id:
            return message
    raise ValueError("工具 Command 缺少相同 call_id 的 ToolMessage")
