"""MCP 客户端、工具发现与远端传输校验。"""

import json
import re
from typing import Any

import httpx
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.extensions.mcp.transport_security import validate_mcp_url

SUPPORTED_TRANSPORTS = ("sse", "streamable_http")


class MCPUnavailableError(RuntimeError):
    """连接器适配器提供的脱敏失败，可按重试语义影响本次运行的工具目录。"""

    def __init__(self, message: str, *, retryable: bool) -> None:
        """记录可公开的提示和是否允许同一 Run 重试。"""
        super().__init__(message)
        self.retryable = retryable


def validate_remote_transport(config: dict[str, Any]) -> None:
    """在客户端入口拒绝非远程连接。"""
    if config.get("transport") not in SUPPORTED_TRANSPORTS:
        raise ValueError("MCP 仅支持 sse 或 streamable_http，不支持 stdio 等其他 transport")
    if set(config) & {"command", "args", "env"}:
        raise ValueError("远程 MCP 不支持 command、args 或 env 进程字段")


def to_camel_case(s: str) -> str:
    """Convert string to lowerCamelCase."""

    # Handle - and _
    s = re.sub(r"[-_]+(.)", lambda m: m.group(1).upper(), s)
    # Lowercase first letter
    if len(s) > 0:
        s = s[0].lower() + s[1:]
    return s


class SharedMCPAuth(httpx.Auth):
    """旧共享工具每次出站核对当前配置，不能跨认证方式沿用共享身份。"""

    requires_request_body = True

    def __init__(self, server, config, *, uid):
        """绑定共享工具装配时捕获的连接字段。"""
        self.slug, self.auth_mode = server.slug, server.auth_mode
        self.uid = uid
        self.endpoint = (config.get("transport"), config.get("url"), dict(config.get("headers") or {}))

    async def async_auth_flow(self, request):
        """共享凭据复用同一出站检查。"""
        await self.validate_request(request)
        yield request

    async def validate_request(self, request):
        """配置撤销在网络副作用前拒绝，内部认证可直接复用此检查。"""
        from yuxi.infrastructure.postgres.manager import pg_manager
        from yuxi.modules.extensions.mcp.repository import runtime_mcp_policy
        from yuxi.shared.errors import PermissionDeniedError, StateConflictError

        if self.auth_mode != "delegation":
            validate_mcp_url(str(request.url), require_https=self.auth_mode not in {"none", "headers"} or bool(self.endpoint[2]))
        async with pg_manager.get_async_session_context() as db:
            policy = await runtime_mcp_policy(db, self.slug, self.uid)
            if policy is None or policy[0].is_login_locked():
                raise PermissionDeniedError("MCP 用户不可用")
            server = policy[1]
            if not server or not server.enabled or server.auth_mode != self.auth_mode:
                raise StateConflictError("MCP 配置已改变，请重新运行")
            if (server.transport, server.url, server.headers or {}) != self.endpoint:
                raise StateConflictError("MCP 配置已改变，请重新运行")
            if request.method == "POST" and request.content:
                payload = json.loads(request.content)
                if payload.get("method") == "tools/call" and payload.get("params", {}).get("name") in (server.disabled_tools or []):
                    raise StateConflictError("MCP 工具已停用")


async def load_mcp_tools(server_slug: str, server_config: dict[str, Any], *, redact_errors: bool = True) -> list[BaseTool]:
    """读取原始目录；个人凭据调用方需要原始认证异常，其余发现错误脱敏。"""
    validate_remote_transport(server_config)
    if "auth" not in server_config:
        raise ValueError("MCP 发现缺少出站认证策略")
    try:
        client = MultiServerMCPClient({server_slug: server_config})  # pyright: ignore[reportArgumentType]
        tools = await client.get_tools()
        for tool in tools:
            if tool.metadata is None:
                tool.metadata = {}
            tool.metadata["id"] = f"mcp__{to_camel_case(server_slug)}__{to_camel_case(tool.name)}"
            tool.handle_tool_error = True
        return tools
    except Exception as exc:
        if not redact_errors:
            raise
        logger.bind(component="mcp", server_slug=server_slug, error_type=type(exc).__name__, available=False).error(
            "component=mcp server_slug={} error_type={} available=false MCP 工具加载失败", server_slug, type(exc).__name__
        )
        raise RuntimeError(f"MCP 服务 '{server_slug}' 工具加载失败") from exc
