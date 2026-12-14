"""个人及 APP 的 Cube 浏览器登记与运行时恢复。"""

import asyncio
import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, Json

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.plugins.abridge.activity import browser_host_origin
from yuxi.modules.extensions.plugins.abridge.browser_enrollment import (
    BrowserBinding,
    read_binding,
    register_browser,
    sign_browser_request,
)
from yuxi.modules.extensions.plugins.abridge.browser_guest import browser_status, prepare_browser, restore_browser, start_browser
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection, connection_settings
from yuxi.modules.identity.models import User
from yuxi.modules.identity.repositories.api_keys import APIKeyRepository
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest, RunOwner
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, StateConflictError


class ManagedBrowserStatus(BaseModel):
    """公开 API 只公开当前用户的登记 ID 和连接状态。"""

    device_id: str
    status: Literal["ready", "connecting"]


class PersonalBrowserStatus(BaseModel):
    """产品页只展示本人浏览器的连接状态。"""

    status: Literal["not_connected", "offline", "connecting", "ready", "paused", "revoked", "unavailable"]


async def provision_managed_browser(scope: ActorScope) -> ManagedBrowserStatus:
    """Public API 只允许 APP Key 代表自己的终端用户登记。"""
    if not scope.app_id or scope.api_key_id is None:
        raise PermissionDeniedError("托管浏览器登记需要 APP Key 和终端用户身份", code="abridge_managed_browser_app_required")
    return await _provision(scope)


async def provision_personal_browser(uid: str) -> PersonalBrowserStatus:
    """为登录用户在其 aBridge 账号上连接一个普通浏览器设备。"""
    result = await _provision(ActorScope(uid=uid, app_id=None))
    return PersonalBrowserStatus(status=result.status)


async def personal_browser_status(uid: str) -> PersonalBrowserStatus:
    """按当前 VM 的安装标识查询 aBridge 登记，刷新页面无需执行来宾命令。"""
    scope = ActorScope(uid=uid, app_id=None)
    async with pg_manager.get_async_session_context() as db:
        await _require_actor(db, scope)
        settings = await connection_settings(db)
    if not _managed_origin_allowed(settings):
        return PersonalBrowserStatus(status="unavailable")
    try:
        instance = await SandboxClient().inspect_browser(uid)
        binding = await read_binding(scope, settings)
    except StateConflictError as exc:
        if exc.code in {"abridge_managed_browser_requires_cube", "abridge_managed_browser_upstream_disabled"}:
            return PersonalBrowserStatus(status="unavailable")
        raise
    if binding is None or instance is None or instance.state == "failed":
        return PersonalBrowserStatus(status="not_connected")
    if binding.status == "revoked" or binding.status == "paused":
        return PersonalBrowserStatus(status=binding.status)
    if not binding.key_issued or binding.installation_id != instance.installation_id:
        return PersonalBrowserStatus(status="not_connected")
    if instance.state == "running" and binding.status == "online":
        return PersonalBrowserStatus(status="ready")
    return PersonalBrowserStatus(status="offline")


class BrowserExecution(BaseModel):
    """仅由已验证的平台委托携带，来自工具参数的身份无效。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str = Field(min_length=1, max_length=128)
    worker_id: str = Field(min_length=1, max_length=128)
    app_id: str | None
    api_key_id: int | None


class BrowserOpen(BaseModel):
    """aBridge 授权后从已登记设备解析的宿主请求。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    subject: str = Field(min_length=1, max_length=160)
    scope: Literal["personal", "managed"]
    issuer: str
    client_id: str
    installation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    device_id: str = Field(min_length=1, max_length=100)
    revision: int = Field(ge=1)
    delegated: bool
    verify_only: bool = False
    host_context: Json[BrowserExecution] | None = None


async def managed_run_delegation(scope: ActorScope, run_id: str, worker_id: str, settings: AbridgeConnection, *, host_context: str) -> str:
    """只为 APP 的当前执行者签发已登记设备的受限委托。"""
    if not scope.app_id or scope.api_key_id is None:
        raise PermissionDeniedError("托管浏览器需要当前 APP 凭据")
    async with pg_manager.get_async_session_context() as db:
        await _require_run(db, scope, run_id, worker_id, settings)
    client = SandboxClient()
    instance = await client.inspect_browser(scope.uid)
    if instance is None:
        raise StateConflictError("请先登记当前用户的托管浏览器", code="abridge_managed_browser_binding_missing")
    if instance.state == "failed":
        raise PermissionDeniedError("沙盒运行环境异常，请联系部署管理员恢复", code="sandbox_unavailable")
    binding = await read_binding(scope, settings)
    if binding is not None:
        binding.require_available()
    if binding is None or binding.installation_id != instance.installation_id or not binding.key_issued:
        raise StateConflictError("请先登记当前用户的托管浏览器", code="abridge_managed_browser_binding_missing")
    await _require_same_instance(scope.uid, instance)
    # 外部请求可能跨越一次租约切换，最后一次数据库复核后立即签发。
    async with pg_manager.get_async_session_context() as db:
        await _require_run(db, scope, run_id, worker_id, settings)
        return sign_browser_request(
            scope.uid,
            settings,
            "/mcp",
            "abridge-delegation",
            installation_id=binding.installation_id,
            revision=binding.revision,
            host_context=host_context,
        )


async def prepare_browser_open(request: BrowserOpen) -> None:
    """仅在 Server 已授权的打开请求中恢复原登记，禁止创建 VM、换绑或发放票据。"""
    execution = request.host_context
    if (
        request.issuer != (os.getenv("YUXI_OIDC_PROVIDER_ISSUER") or get_public_url() + "/api/auth/provider").rstrip("/")
        or request.client_id != os.getenv("YUXI_OIDC_PROVIDER_CLIENT_ID", "abridge")
        or request.delegated != (execution is not None)
        or (request.scope == "managed") != bool(execution and execution.app_id)
    ):
        raise PermissionDeniedError("浏览器宿主请求身份不匹配")
    scope = ActorScope(request.subject, execution.app_id if execution else None, execution.api_key_id if execution else None)
    settings = await connection_settings()
    if settings.service_origin != browser_host_origin():
        raise StateConflictError("浏览器宿主与当前运行环境不匹配")
    owner = RunOwner(run_id=execution.run_id, worker_id=execution.worker_id) if execution else None
    await _require_access(scope, settings, owner)
    client = SandboxClient()
    instance = await client.inspect_browser(scope.uid)
    if instance is None or instance.installation_id != request.installation_id:
        raise StateConflictError("运行环境已替换，请重试", code="sandbox_changed")
    # 连接确认后的最终复核只读。设备、授权和凭据版本由 Server 在建会话前再次核对。
    if request.verify_only:
        if instance.state != "running":
            raise StateConflictError("运行环境已改变", code="sandbox_changed")
        await _require_access(scope, settings, owner)
        return
    binding = await read_binding(scope, settings, existing=True)
    if (
        binding is None
        or not binding.key_issued
        or (binding.device_id, binding.installation_id, binding.revision) != (request.device_id, request.installation_id, request.revision)
    ):
        raise StateConflictError("沙盒浏览器登记已改变，请重试", code="abridge_managed_browser_stale")
    binding.require_available()
    await _require_access(scope, settings, owner)
    target = BrowserRequest(uid=scope.uid, identity=instance.identity, owner=owner)
    guest = await restore_browser(client, target, online=binding.status == "online" and instance.state == "running")
    if guest is not None:
        if not guest.matches(binding, settings):
            raise PermissionDeniedError("沙盒浏览器绑定已丢失，请重新连接", code="abridge_managed_browser_binding_missing")
        if guest.status != "running":
            await _require_access(scope, settings, owner)
            await start_browser(client, target, settings, binding, token=None)
    await _require_same_instance(scope.uid, instance)
    await _require_access(scope, settings, owner)


async def _provision(scope: ActorScope) -> ManagedBrowserStatus:
    """使用 aBridge 登记当前来宾，并核对同一绑定的本地和远端状态。"""
    settings, _ = await _installation_access(scope)

    client = SandboxClient()
    existing = await client.inspect_browser(scope.uid)
    binding = await read_binding(scope, settings)
    if binding is not None:
        binding.require_available()
    await _installation_access(scope, settings)
    try:
        instance, guest = await prepare_browser(
            client, BrowserRequest(uid=scope.uid, identity=existing.identity if existing else None, owner=None)
        )
    except StateConflictError as exc:
        if scope.app_id and exc.code == "sandbox_unavailable":
            raise StateConflictError("当前 APP 终端用户的运行环境异常，请联系部署管理员恢复", code=exc.code) from None
        raise
    target = BrowserRequest(uid=scope.uid, identity=instance.identity, owner=None)
    installation = instance.installation_id

    # 登记接口按预检版本比较并交换，准备 VM 期间发生换绑会返回冲突。
    if guest.status != "unbound" and (
        guest.browser_origin != settings.public_origin
        or binding is None
        or guest.device_id != binding.device_id
        or guest.revision is None
        or guest.revision > binding.revision
    ):
        raise StateConflictError("浏览器绑定与 aBridge 登记不一致，请核对设备归属", code="abridge_managed_browser_binding_changed")
    replace = binding is not None and (
        binding.installation_id != installation or (binding.key_issued and not guest.matches(binding, settings))
    )
    if binding is None or replace or not binding.key_issued:
        _, username = await _installation_access(scope, settings, instance=instance)
        binding = await register_browser(scope, settings, installation, binding, replace=replace, username=username)

    if guest.status != "running" or not guest.matches(binding, settings):
        await _installation_access(scope, settings, instance=instance)
        await start_browser(client, target, settings, binding, token=binding.bootstrap_token)
    ready = await _wait_browser_online(client, scope, target, settings, binding)
    await _installation_access(scope, settings, instance=instance)
    return ManagedBrowserStatus(device_id=binding.device_id, status="ready" if ready else "connecting")


async def _wait_browser_online(
    client: SandboxClient, scope: ActorScope, target: BrowserRequest, settings: AbridgeConnection, binding: BrowserBinding
) -> bool:
    """以内外两端对同一设备和版本的确认判定就绪。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 4
    while True:
        current = await read_binding(scope, settings)
        if current is None or current.device_id != binding.device_id or current.revision != binding.revision:
            raise StateConflictError("aBridge 托管浏览器登记已改变，请重试", code="abridge_managed_browser_stale")
        current.require_available()
        if current.status == "online":
            guest = await browser_status(client, target)
            if guest.ready(current, settings):
                return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.5)


async def _require_access(scope: ActorScope, settings: AbridgeConnection, owner: RunOwner | None) -> None:
    """直连也要复核当前用户和部署，委托还需核验执行身份。"""
    async with pg_manager.get_async_session_context() as db:
        if owner:
            await _require_run(db, scope, owner.run_id, owner.worker_id, settings)
        else:
            await _authorized_settings(db, scope, settings)


async def _require_run(db, scope: ActorScope, run_id: str, worker_id: str, settings: AbridgeConnection) -> None:
    """核对发起人的权限和当前执行身份，租约核验放在最后。"""
    await _authorized_settings(db, scope, settings)
    run = await AgentRunRepository(db).get_run_for_user(run_id, scope.uid)
    if (
        run is None
        or (run.app_id, run.api_key_id) != (scope.app_id, scope.api_key_id)
        or run.status != "running"
        or run.runtime_cleanup_pending
        or not worker_id
        or run.worker_id != worker_id
        or run.lease_expires_at is None
        or run.lease_expires_at <= utc_now()
    ):
        raise PermissionDeniedError("托管浏览器需要当前执行身份和有效运行租约")


async def _require_same_instance(uid: str, instance: BrowserInstance) -> None:
    """已鉴权的请求在登记、启动和签发前确认仍是原安装。"""
    current = await SandboxClient().inspect_browser(uid)
    if current is None or current.identity != instance.identity:
        raise StateConflictError("运行环境已替换，请重试", code="sandbox_changed")


async def _require_actor(db, scope: ActorScope) -> User:
    """复核个人或 APP 终端用户，以及发起本次运行的 Key 和所属用户。"""
    users = UserRepository(db)
    actor = await users.get_by_uid(scope.uid)
    if actor is None or actor.is_deleted or actor.is_login_locked():
        raise PermissionDeniedError("托管浏览器用户不可用")
    if actor.user_kind == "human" and scope.app_id is None:
        if scope.api_key_id is None:
            return actor
        owner = actor
    elif actor.user_kind == "end_user" and scope.app_id and actor.app_id == scope.app_id and scope.api_key_id:
        owner = await users.get_by_id(actor.owner_user_id)
    else:
        raise PermissionDeniedError("托管浏览器用户不可用")
    if owner is None or owner.user_kind != "human" or owner.is_deleted or owner.is_login_locked():
        raise PermissionDeniedError("托管浏览器 APP 所有者不可用")
    access = await APIKeyRepository(db).get_accessible(api_key_id=scope.api_key_id, requester_user_id=owner.id, is_superadmin=False)
    key = access.api_key
    if key is None or not key.is_valid() or key.app_id != scope.app_id or key.access_level not in {"agents", "full"}:
        raise PermissionDeniedError("托管浏览器 API Key 不可用")
    return actor


async def _installation_access(
    scope: ActorScope, expected: AbridgeConnection | None = None, *, instance: BrowserInstance | None = None
) -> tuple[AbridgeConnection, str]:
    """首次访问先鉴权。后续写入前先等 Runner 核实安装，再核对当前授权。"""
    if instance is not None:
        await _require_same_instance(scope.uid, instance)
    async with pg_manager.get_async_session_context() as db:
        return await _authorized_settings(db, scope, expected)


async def _authorized_settings(db, scope: ActorScope, expected: AbridgeConnection | None) -> tuple[AbridgeConnection, str]:
    """确保当前主体仍可使用这次请求选择的部署。"""
    actor = await _require_actor(db, scope)
    current = await connection_settings(db)
    if scope.app_id is not None and not current.allow_shadow_managed_browser:
        raise PermissionDeniedError("未允许 APP 终端用户使用 aBridge 托管浏览器", code="abridge_managed_browser_disabled")
    if not _managed_origin_allowed(current):
        raise StateConflictError("aBridge 需要可达的 HTTPS 来源；HTTP 部署需显式开启", code="abridge_managed_browser_invalid_origin")
    if expected is not None and current != expected:
        raise StateConflictError("aBridge 部署已改变，请重试")
    return current, actor.username


def _managed_origin_allowed(settings: AbridgeConnection) -> bool:
    """默认使用 HTTPS，显式开启时只接受配置的 HTTP 来源。"""
    return settings.configured and (
        settings.public_origin.startswith("https://")
        or (settings.public_origin.startswith("http://") and os.getenv("ABRIDGE_ALLOW_INSECURE_HTTP") == "true")
    )
