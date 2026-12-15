"""从智能体运行上下文装配 aBridge 专属 MCP 连接。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from yuxi.modules.abridge.client.mcp import AbridgeAuth, abridge_http_client
from yuxi.modules.abridge.config import AbridgeConfig
from yuxi.modules.abridge.services.personal_browser import BrowserExecution
from yuxi.modules.extensions.mcp.runtime import MCPUnavailableError
from yuxi.shared.errors import PermissionDeniedError, StateConflictError

if TYPE_CHECKING:
    from yuxi.modules.agents.runtime.context import BaseContext


async def abridge_mcp_connection(*, uid: str, before_request=None, context: BaseContext | None = None) -> dict:
    """按部署地址和当前身份装配 SDK 认证。"""
    if not uid:
        raise StateConflictError("aBridge 请求缺少当前用户身份")
    scope = context.actor_scope if context else None
    if scope and scope.uid != uid:
        raise PermissionDeniedError("aBridge 缺少匹配的执行身份")
    if scope and scope.app_id is not None:
        raise MCPUnavailableError("aBridge 设备仅供个人用户使用", retryable=False)
    execution = None
    if scope and context.run_id and context.worker_id:
        execution = BrowserExecution(run_id=context.run_id, worker_id=context.worker_id, api_key_id=scope.api_key_id)
    settings = AbridgeConfig.from_env()
    if not settings.configured:
        raise StateConflictError("aBridge 未配置")
    return {
        "url": settings.service_origin + "/mcp",
        "auth": AbridgeAuth(uid, settings, before_request, host_context=execution.model_dump_json() if execution else None),
        "httpx_client_factory": abridge_http_client,
    }
