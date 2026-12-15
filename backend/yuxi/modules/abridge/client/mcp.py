"""设备查询和智能体共用的 MCP 出站认证和传输。"""

import httpx

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.abridge.config import AbridgeConfig
from yuxi.modules.identity.provider import ProviderError
from yuxi.modules.identity.services.provider import ProviderService
from yuxi.shared.errors import PermissionDeniedError, StateConflictError


class AbridgeAuth(httpx.Auth):
    """出站前核对目标与用户，短期令牌不进入持久连接或工具元数据。"""

    requires_request_body = True

    def __init__(self, uid: str, settings: AbridgeConfig, before_request=None, *, host_context: str | None = None):
        """固定当前用户和出站地址。"""
        self.uid = uid
        self.settings = settings
        self.before_request = before_request
        self.host_context = host_context

    async def async_auth_flow(self, request):
        """令牌仅用于部署指定的 MCP 端点。"""
        if not self.settings.configured:
            raise StateConflictError("aBridge 未配置或身份签发已关闭")
        if request.url.copy_with(query=None) != httpx.URL(self.settings.service_origin + "/mcp"):
            raise StateConflictError("aBridge 请求目标与配置不一致")
        if self.before_request is not None:
            await self.before_request(request)
        request.headers["Authorization"] = "Bearer " + await self._issue_token()
        yield request

    async def _issue_token(self) -> str:
        """出站时校验有效人类用户，拒绝被停用的账号。"""
        try:
            return await issue_abridge_delegation(self.uid, self.settings.public_origin + "/mcp", host_context=self.host_context)
        except ProviderError as exc:
            if exc.status != 403:
                raise
            raise PermissionDeniedError(exc.description) from exc


async def issue_abridge_delegation(uid: str, audience: str, *, host_context: str | None = None) -> str:
    """只供可信运行上下文调用，短期委托仍由 aBridge 执行本地设备授权。"""
    async with pg_manager.get_async_session_context() as db:
        service = ProviderService(db)
        user = await service.active_user(uid)
        return service.sign(
            user.uid,
            audience,
            "abridge-delegation",
            60,
            scope="devices:read devices:operate",
            name=user.username,
            client_id=service.config.client_id,
            **({"host_context": host_context} if host_context else {}),
        )


class _DelegationHttpClient(httpx.AsyncClient):
    """在单次 MCP 会话内保留 SDK 通知写入器可能丢弃的执行撤权。"""

    _denied: PermissionDeniedError | None = None

    async def send(self, request, **kwargs):
        """记录本地出站授权拒绝，远端 HTTP 与传输错误保持原语义。"""
        try:
            return await super().send(request, **kwargs)
        except PermissionDeniedError as exc:
            if request.method != "DELETE":
                self._denied = exc
            raise

    async def __aexit__(self, exc_type, exc_value, traceback):
        """SDK 将通知失败转换为流关闭时，向同次调用恢复原拒绝。"""
        await super().__aexit__(exc_type, exc_value, traceback)
        # 工具适配器会先暂存异常，再退出 HTTP 会话；通知写入失败时这里也可能收到 None。
        if self._denied is not None and (exc_value is None or isinstance(exc_value, Exception)):
            raise self._denied from None


def abridge_http_client(headers=None, timeout=None, auth=None) -> httpx.AsyncClient:
    """内部通信不使用环境代理，拒绝携带委托跟随重定向。"""
    return _DelegationHttpClient(headers=headers, timeout=timeout, auth=auth, trust_env=False, follow_redirects=False)
