"""MCP 共享与个人凭据统一的地址和传输安全策略。"""

import os
from urllib.parse import urlsplit

import httpx

from yuxi.shared.errors import InvalidOperationError


def validate_mcp_url(value: str, *, require_https: bool = True, origins: set[str] | None = None, oauth_callback: bool = False) -> str:
    """校验地址与来源，OAuth 回调只接受明确登记的实验 HTTP 例外。"""
    try:
        parsed = urlsplit(value)
        _ = parsed.port
        valid = (
            parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and not any(c.isspace() for c in value)
            and parsed.scheme in {"http", "https"}
        )
    except ValueError:
        valid = False
    if not valid:
        raise InvalidOperationError("连接器地址必须是有效的 HTTP 或 HTTPS 地址，且不能包含凭据或片段", code="mcp_invalid_url")

    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origins is not None and origin not in origins:
        raise InvalidOperationError("连接器请求来源与配置不一致", code="mcp_untrusted_origin")
    if parsed.scheme == "https" or (not require_https and not oauth_callback):
        return value

    environment = os.getenv("YUXI_ENV", "").strip().lower()
    allowed_origins = []
    if not oauth_callback:
        if environment in {"dev", "development", "test"} and os.getenv("MCP_ALLOW_INSECURE_HTTP", "").strip().lower() == "true":
            return value
        allowed_origins = os.getenv("MCP_HTTP_ALLOWED_ORIGINS", "").split(",")

    # 已有隔离实验部署使用此来源列表；它仍不能作为生产环境例外。
    if environment not in {"prod", "production"}:
        allowed_origins += os.getenv("MCP_OAUTH_LAB_HTTP_ORIGINS", "").split(",")
    for item in allowed_origins:
        item = item.strip()
        try:
            allowed = urlsplit(item)
            if allowed.scheme != "http" or allowed.path or allowed.query or allowed.fragment or allowed.username is not None:
                continue
            # 与实际出站客户端保持相同的主机名和默认端口规范化，仍只匹配完整来源。
            if httpx.URL(origin) == httpx.URL(item):
                return value
        except (ValueError, httpx.InvalidURL):
            continue
    if oauth_callback:
        raise InvalidOperationError("OAuth 回调要求公开站点使用 HTTPS，请检查 YUXI_PUBLIC_URL。", code="mcp_oauth_callback_https_required")
    raise InvalidOperationError(
        "连接器认证要求 HTTPS；隔离开发环境可显式开启 MCP_ALLOW_INSECURE_HTTP，"
        "特殊内网部署需由管理员配置 MCP_HTTP_ALLOWED_ORIGINS。HTTP 会明文传输凭据。",
        code="mcp_https_required",
    )
