"""知识库上传、处理参数与图片代理 URL 的无状态共享工具。"""

import hashlib
from urllib.parse import quote

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.knowledge.chunking.presets import resolve_chunk_processing_params

# Web 上传请求与持久 Job payload 的既有协议键；只在上传元数据边界读取。
PREPROCESSED_UPLOADS_KEY = "_preprocessed_map"

_DROPPED_PROCESSING_PARAM_KEYS = {
    PREPROCESSED_UPLOADS_KEY,
    "auto_index",
    "content_hashes",
    "file_sizes",
    "source_paths",
    "source_path",
    "parent_id",
    "enable_ocr",
    "ocr_engine_config",
}


def content_parser_id(processing_params: dict | None) -> str:
    """摄取指纹中的解析器身份。未指定时与空引擎视为同一种处理。"""

    return str((processing_params or {}).get("ocr_engine") or "")


def sanitize_processing_params(params: dict | None) -> dict | None:
    """移除不应写入单文件元数据的参数。"""
    if not params:
        return None

    return {key: value for key, value in params.items() if key not in _DROPPED_PROCESSING_PARAM_KEYS}


async def calculate_content_hash(data: bytes | bytearray) -> str:
    """计算文件内容的 SHA-256 哈希值。"""
    return hashlib.sha256(data).hexdigest()


def resolve_processing_params(
    kb_additional_params: dict | None,
    file_processing_params: dict | None,
    request_params: dict | None = None,
) -> dict:
    """合并文件与请求中的处理参数；分块参数按 KB 配置解析并覆盖同名键。"""
    merged_params = sanitize_processing_params(merge_processing_params(file_processing_params, request_params)) or {}
    chunk_params = resolve_chunk_processing_params(
        kb_additional_params=kb_additional_params,
        file_processing_params=file_processing_params,
        request_params=request_params,
    )
    merged_params.update(chunk_params)
    return merged_params


def merge_processing_params(metadata_params: dict | None, request_params: dict | None) -> dict:
    """合并处理参数，请求参数覆盖元数据中的同名键。"""
    merged_params = {**(metadata_params or {}), **(request_params or {})}

    logger.debug(
        "Merged processing params: "
        f"metadata_keys={list(metadata_params.keys()) if metadata_params else []}, "
        f"request_keys={list(request_params.keys()) if request_params else []}, "
        f"merged_keys={list(merged_params.keys())}"
    )
    return merged_params


def markdown_prefix(kb_id: str, file_id: str) -> str:
    """同一文件的所有正文版本。"""
    return f"{kb_id}/parsed/{file_id}/"


def markdown_object_key(kb_id: str, file_id: str, attempt: str) -> str:
    """一次解析或编辑生成的正文对象。"""
    return f"{markdown_prefix(kb_id, file_id)}{attempt}/document.md"


def image_prefix(kb_id: str, file_id: str, attempt: str | None = None) -> str:
    """省略版本时包含本文件的全部图片。编辑正文可以沿用原图片版本。"""
    prefix = f"{kb_id}/kb-images/{file_id}/"
    return prefix if attempt is None else f"{prefix}{attempt}/"


def build_kb_image_proxy_url(object_name: str) -> str:
    """构建知识库图片的后端鉴权代理 URL。

    私有图片按文件和解析版本分目录，旧版图片直接位于 kb-images 下。
    路径参数只保留 ``kb-images/...`` 部分，保留斜杠并编码其余字符。
    """
    kb_id, separator, relative_path = object_name.partition("/")
    if not kb_id or not separator or not relative_path.startswith("kb-images/"):
        raise ValueError("知识库图片对象名必须符合 {kb_id}/kb-images/{filename} 格式")
    return f"/api/knowledge/knowledge-bases/{kb_id}/images/{quote(relative_path, safe='/')}"
