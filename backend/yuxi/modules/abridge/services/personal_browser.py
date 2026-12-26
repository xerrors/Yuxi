"""个人 Cube 浏览器登记与运行时恢复。"""

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, Json

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.abridge.client.browser_enrollment import read_binding, register_browser
from yuxi.modules.abridge.config import AbridgeConfig
from yuxi.modules.abridge.integrations.sandbox.browser_guest import browser_status, restore_browser, start_browser
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.identity.provider import provider_issuer
from yuxi.modules.identity.repositories.api_keys import APIKeyRepository
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest, RunOwner
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, StateConflictError, UpstreamError


class PersonalBrowserStatus(BaseModel):
    """设备在线状态由设备列表展示，休眠不影响授权。"""

    device_id: str | None = None
    status: Literal["not_authorized", "authorized", "reauthorize", "paused", "revoked", "unavailable"]


async def personal_browser_status(uid: str) -> PersonalBrowserStatus:
    """按当前 VM 的安装标识查询 aBridge 登记，刷新页面无需执行来宾命令。"""
    await _require_access(uid)
    settings = AbridgeConfig.from_env()
    if not settings.browser_configured:
        return PersonalBrowserStatus(status="unavailable")
    try:
        instance = await SandboxClient().inspect_browser(uid)
        binding = await read_binding(uid, settings)
    except StateConflictError as exc:
        if exc.code in {"abridge_managed_browser_requires_cube", "abridge_managed_browser_upstream_disabled"}:
            return PersonalBrowserStatus(status="unavailable")
        raise
    if binding is None:
        return PersonalBrowserStatus(status="not_authorized")
    if binding.status == "revoked":
        return PersonalBrowserStatus(status="revoked")
    if binding.status == "paused":
        return PersonalBrowserStatus(status="paused", device_id=binding.device_id)
    if not binding.key_issued or instance is None or binding.installation_id != instance.installation_id:
        return PersonalBrowserStatus(status="reauthorize")
    return PersonalBrowserStatus(status="authorized", device_id=binding.device_id)


class BrowserExecution(BaseModel):
    """仅由已验证的平台委托携带，来自工具参数的身份无效。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    run_id: str = Field(min_length=1, max_length=128)
    worker_id: str = Field(min_length=1, max_length=128)
    app_id: None = Field(default=None, exclude=True)  # 只接受旧版个人委托中的空字段，不再发送。
    api_key_id: int | None


class BrowserOpen(BaseModel):
    """aBridge 授权后从已登记设备解析的宿主请求。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    subject: str = Field(min_length=1, max_length=160)
    scope: Literal["personal"]
    issuer: str
    client_id: str
    installation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    device_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=1)
    browser_origin: str
    online: bool
    delegated: bool
    verify_only: bool = False
    host_context: Json[BrowserExecution] | None = None


async def prepare_browser_open(request: BrowserOpen) -> None:
    """仅在 Server 已授权的打开请求中恢复原登记，禁止创建 VM、换绑或发放票据。"""
    execution = request.host_context
    if (
        request.issuer != provider_issuer()
        or request.client_id != os.getenv("YUXI_OIDC_PROVIDER_CLIENT_ID", "abridge")
        or request.delegated != (execution is not None)
    ):
        raise PermissionDeniedError("浏览器宿主请求身份不匹配")
    uid = request.subject
    settings = AbridgeConfig.for_browser()
    await _require_access(uid, execution)
    if request.browser_origin != settings.public_origin:
        raise StateConflictError("浏览器宿主与当前运行环境不匹配")
    client = SandboxClient()
    instance = await client.inspect_browser(uid)
    if instance is None or instance.installation_id != request.installation_id:
        raise StateConflictError("运行环境已替换，请重试", code="sandbox_changed")
    # 连接确认后的最终复核只读。设备、授权和凭据版本由 Server 在建会话前再次核对。
    if request.verify_only and instance.state != "running":
        raise StateConflictError("运行环境已改变", code="sandbox_changed")
    await _require_access(uid, execution)
    if request.verify_only:
        return
    # 已认证的 Server 从已兑换的登记生成快照。在线只可跳过来宾读取，仍须在锁内核验原实例。
    owner = RunOwner(run_id=execution.run_id, worker_id=execution.worker_id) if execution else None
    target = BrowserRequest(uid=uid, identity=instance.identity, owner=owner)
    guest = await restore_browser(client, target, online=request.online and instance.state == "running")
    if guest is not None:
        if not guest.matches(request, settings):
            raise PermissionDeniedError("沙盒浏览器绑定已丢失，请在运行环境重新授权", code="abridge_managed_browser_binding_missing")
        if guest.status != "running":
            await _require_access(uid, execution)
            await start_browser(client, target, settings, request, token=None)
    # Server 确认浏览器连接后必须发起 verify_only，最终复核放在那次请求中。


async def authorize_personal_browser(uid: str, *, browser_token: str) -> PersonalBrowserStatus:
    """用户显式授权当前运行实例。已有有效绑定不换钥，也无需启动浏览器。"""
    settings = AbridgeConfig.for_browser()
    await _require_access(uid)
    client = SandboxClient()
    target = BrowserRequest(uid=uid, identity=browser_token, owner=None)
    instance = await _running_instance(client, target)
    binding = await read_binding(uid, settings)
    if binding is not None:
        binding.require_available()
    guest = await browser_status(client, target)
    replace = guest.requires_replacement(binding, settings, instance.installation_id)
    if binding is None or replace or not binding.key_issued:
        # 外部读取可能跨过重建或撤权。先核对实例，签发登记委托时再锁定用户。
        await _running_instance(client, target)
        binding = await register_browser(uid, settings, instance.installation_id, binding, replace=replace)
        await _running_instance(client, target)
        await _require_access(uid)
        try:
            guest = await start_browser(client, target, settings, binding, token=binding.bootstrap_token)
        except UpstreamError:
            # 交接可能已生效但丢了回执。只回读原实例，与下方服务端登记交叉核对，不重发票据。
            guest = await browser_status(client, target)
    # 客户端负责交接和握手。只核对一次已生效的版本，不能把候选绑定当作成功。
    current = await read_binding(uid, settings)
    if current is not None:
        current.require_available()
    if (
        current is None
        or not current.key_issued
        or current.installation_id != instance.installation_id
        or current.device_id != binding.device_id
        or current.revision != binding.revision
        or not guest.matches(current, settings)
    ):
        raise StateConflictError("浏览器授权未确认，请刷新后重试", code="abridge_managed_browser_stale")
    await _running_instance(client, target)
    await _require_access(uid)
    return PersonalBrowserStatus(status="authorized")


async def _running_instance(client: SandboxClient, target: BrowserRequest) -> BrowserInstance:
    """确认还是用户同意授权的运行实例，不创建或唤醒环境。"""
    current = await client.inspect_browser(target.uid)
    if current is None or current.state != "running" or current.identity != target.identity:
        raise StateConflictError("沙盒未启动或已经重建，请刷新运行环境", code="sandbox_changed")
    return current


async def _require_access(uid: str, execution: BrowserExecution | None = None) -> None:
    """登记和直连只校验本人。平台委托还须复核个人 Key 和当前执行租约。"""
    async with pg_manager.get_async_session_context() as db:
        actor = await UserRepository(db).get_by_uid(uid)
        if actor is None or actor.user_kind != "human" or actor.is_deleted or actor.is_login_locked():
            raise PermissionDeniedError("沙盒浏览器仅供有效个人用户使用")
        if execution is None:
            return
        if execution.api_key_id is not None:
            access = await APIKeyRepository(db).get_accessible(
                api_key_id=execution.api_key_id, requester_user_id=actor.id, is_superadmin=False
            )
            key = access.api_key
            if key is None or not key.is_valid() or key.app_id is not None or key.access_level not in {"agents", "full"}:
                raise PermissionDeniedError("托管浏览器 API Key 不可用")
        run = await AgentRunRepository(db).get_run_for_user(execution.run_id, uid)
        if (
            run is None
            or run.app_id is not None
            or run.api_key_id != execution.api_key_id
            or run.status != "running"
            or run.runtime_cleanup_pending
            or run.worker_id != execution.worker_id
            or run.lease_expires_at is None
            or run.lease_expires_at <= utc_now()
        ):
            raise PermissionDeniedError("托管浏览器需要当前执行身份和有效运行租约")
