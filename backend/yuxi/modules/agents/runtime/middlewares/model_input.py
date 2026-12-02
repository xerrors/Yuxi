from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI

from yuxi.modules.agents.tool_results import SAVED_MEDIA_KEY

_TOOL_IMAGE_USER_TEXT = "Images returned by tools are attached below. Inspect them when answering."
_IMAGE_ERROR_TERMS = ("image", "vision", "multimodal", "multi-modal")
_REJECTION_TERMS = (
    "does not support",
    "no endpoints found that support",
    "not allowed",
    "not a vlm",
    "not supported",
    "text-only prompts",
    "unsupported",
)


class ImageInputCompatibilityMiddleware(AgentMiddleware[Any, Any, Any]):
    """桥接工具图片，按本次启用的工具决定 OCR 回退。

    不声明中间件 tools，避免 create_agent 无条件注入 OCR 工具，绕过配置开关。
    """

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        request, image_paths = _prepare_tool_images(request)
        try:
            return handler(request)
        except Exception as exc:  # noqa: BLE001
            if _has_image(request.messages) and _is_image_input_rejection(exc):
                return _ocr_fallback_response(image_paths, enabled=_ocr_tool_enabled(request))
            raise

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        request, image_paths = _prepare_tool_images(request)
        try:
            return await handler(request)
        except Exception as exc:  # noqa: BLE001
            if _has_image(request.messages) and _is_image_input_rejection(exc):
                return _ocr_fallback_response(image_paths, enabled=_ocr_tool_enabled(request))
            raise


def _prepare_tool_images(request: ModelRequest) -> tuple[ModelRequest, list[str]]:
    """共用 OCR 位置索引，处理工具图片并收集尚未请求 OCR 的路径。"""
    bridge_images = isinstance(request.model, ChatOpenAI)
    bridged_messages = []
    pending_images: list[dict[str, Any]] = []
    image_paths: dict[str, None] = {}
    latest_ocr_call_by_path: dict[str, int] = {}
    for index, message in enumerate(request.messages):
        if not isinstance(message, AIMessage):
            continue
        for tool_call in message.tool_calls:
            if tool_call.get("name") != "ocr_parse_file":
                continue
            file_path = tool_call.get("args", {}).get("file_path")
            if isinstance(file_path, str) and file_path:
                latest_ocr_call_by_path[file_path] = index

    def flush_pending_images() -> None:
        """在整组工具结果之后附加待桥接图片。"""
        if not pending_images:
            return
        bridged_messages.append(HumanMessage(content_blocks=[{"type": "text", "text": _TOOL_IMAGE_USER_TEXT}, *pending_images]))
        pending_images.clear()

    for index, message in enumerate(request.messages):
        if not isinstance(message, ToolMessage):
            flush_pending_images()
            bridged_messages.append(message)
            continue

        image_path = message.additional_kwargs.get("read_file_path")
        if not isinstance(image_path, str) or not image_path:
            message = _prepare_saved_images_for_ocr(message, index, latest_ocr_call_by_path, image_paths)
        blocks = message.content_blocks
        image_blocks = [block for block in blocks if block.get("type") == "image"]
        if not image_blocks:
            bridged_messages.append(message)
            continue

        ocr_fallback_requested = isinstance(image_path, str) and latest_ocr_call_by_path.get(image_path, -1) > index
        if isinstance(image_path, str) and image_path and not ocr_fallback_requested:
            image_paths.setdefault(image_path, None)
        if not ocr_fallback_requested and not bridge_images:
            bridged_messages.append(message)
            continue
        if not ocr_fallback_requested:
            pending_images.extend(image_blocks)
        text = "\n".join(block["text"] for block in blocks if block.get("type") == "text" and isinstance(block.get("text"), str))
        bridged_messages.append(
            message.model_copy(
                update={
                    "content": text
                    or (
                        f"{message.name or 'Tool'} returned {len(image_blocks)} image(s). "
                        + (
                            "OCR fallback was requested for this image."
                            if ocr_fallback_requested
                            else "The image content is attached in the following user message for visual inspection."
                        )
                    )
                }
            )
        )

    flush_pending_images()
    if bridged_messages == request.messages:
        return request, list(image_paths)
    return request.override(messages=bridged_messages), list(image_paths)


def _prepare_saved_images_for_ocr(
    message: ToolMessage, index: int, latest_ocr_call_by_path: dict[str, int], image_paths: dict[str, None]
) -> ToolMessage:
    """按落盘时的原始块位置收集 OCR 路径，仅从模型视图移除已请求的图。"""
    records = message.additional_kwargs.get(SAVED_MEDIA_KEY)
    if not isinstance(records, list) or not isinstance(message.content, list):
        return message

    processed = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        position, path = record.get("index"), record.get("path")
        if type(position) is not int or not 0 <= position < len(message.content) or not isinstance(path, str) or not path:
            continue
        block = message.content[position]
        if not isinstance(block, dict) or block.get("type") != "image":
            continue
        if latest_ocr_call_by_path.get(path, -1) > index:
            processed.add(position)
        else:
            image_paths.setdefault(path, None)

    if not processed:
        return message
    return message.model_copy(update={"content": [block for pos, block in enumerate(message.content) if pos not in processed]})


def _ocr_tool_enabled(request: ModelRequest) -> bool:
    """以本次模型请求的工具集决定是否允许 OCR 回退。"""
    return any(getattr(tool, "name", None) == "ocr_parse_file" for tool in request.tools)


def _ocr_fallback_response(image_paths: list[str], *, enabled: bool) -> ModelResponse:
    if not enabled:
        message = "当前模型不支持图片输入，且 OCR 解析工具未启用，请启用该工具或更换支持图片输入的模型。"
        return ModelResponse(result=[AIMessage(content=message)])
    if not image_paths:
        return ModelResponse(result=[AIMessage(content="当前模型无法读取图片，且没有可供 OCR 工具解析的文件路径。")])

    tool_calls = [
        {
            "name": "ocr_parse_file",
            "args": {"file_path": path},
            "id": f"call_ocr_{uuid4().hex}",
        }
        for path in image_paths
    ]
    return ModelResponse(
        result=[
            AIMessage(
                content="当前模型不支持图片输入，正在改用 OCR 工具提取图片文字。",
                tool_calls=tool_calls,
            )
        ]
    )


def _has_image(messages: list[Any]) -> bool:
    return any(
        isinstance(block, dict) and block.get("type") in {"image", "image_url", "input_image"}
        for message in messages
        for block in getattr(message, "content_blocks", [])
    )


def _is_image_input_rejection(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code not in {400, 404, 415, 422} and not isinstance(exc, ValueError):
        return False

    detail = str(exc).lower()
    return any(term in detail for term in _IMAGE_ERROR_TERMS) and any(term in detail for term in _REJECTION_TERMS)
