"""个人及 APP 的 Cube 浏览器登记与 APP 运行委托。"""

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.plugins.abridge.browser_enrollment import (
    BrowserBinding,
    read_binding,
    register_browser,
    sign_browser_request,
)
from yuxi.modules.extensions.plugins.abridge.browser_guest import browser_status, require_browser_client, start_browser
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection, connection_settings
from yuxi.modules.identity.models import User
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.modules.identity.services.public_auth import require_live_app_actor
from yuxi.modules.sandbox.context import sandbox_run_owner
from yuxi.modules.sandbox.environment import get_sandbox_provider
from yuxi.modules.sandbox.locks import browser_wake_lock_key
from yuxi.modules.sandbox.repositories.environments import RegisteredSandbox, registered_sandbox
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
        instance = await registered_sandbox(db, uid)
    provider = get_sandbox_provider()
    if provider.backend != "cube" or not _managed_origin_allowed(settings):
        return PersonalBrowserStatus(status="unavailable")
    try:
        binding = await read_binding(scope, settings)
    except StateConflictError as exc:
        if exc.code == "abridge_managed_browser_upstream_disabled":
            return PersonalBrowserStatus(status="unavailable")
        raise
    if binding is None or instance is None or instance.state == "failed":
        return PersonalBrowserStatus(status="not_connected")
    if binding.installation_id != hashlib.sha256(instance.sandbox_id.encode()).hexdigest():
        return PersonalBrowserStatus(status="not_connected")
    if binding.status == "revoked" or binding.status == "paused":
        return PersonalBrowserStatus(status=binding.status)
    if not binding.key_issued:
        return PersonalBrowserStatus(status="not_connected")
    if instance.state == "running" and binding.status == "online":
        return PersonalBrowserStatus(status="ready")
    return PersonalBrowserStatus(status="offline")


async def managed_run_delegation(scope: ActorScope, run_id: str, worker_id: str, settings: AbridgeConnection) -> str:
    """只为 APP 的当前执行者签发已登记设备的受限委托。

    任何 MCP 报文（发现、devices 调用、session_open）都走这里；签发只核对当前授权，
    不唤醒 VM、不启动来宾浏览器，休眠设备仍可被 APP 列出。唤醒只发生在 session_open 钩子。
    """
    sandbox = await _app_run_sandbox(scope, run_id, worker_id, settings)
    instance = sandbox.identity
    if sandbox.state == "failed":
        raise PermissionDeniedError("沙盒运行环境异常，请联系部署管理员恢复", code="sandbox_unavailable")
    binding = await read_binding(scope, settings)
    if binding is not None:
        binding.require_available()
    if binding is None or binding.installation_id != hashlib.sha256(instance[1].encode()).hexdigest() or not binding.key_issued:
        raise StateConflictError("请先登记当前用户的托管浏览器", code="abridge_managed_browser_binding_missing")
    current = await _app_run_sandbox(scope, run_id, worker_id, settings)
    if current.identity != instance:
        raise StateConflictError("运行环境已替换，请重试", code="sandbox_changed")
    return sign_browser_request(
        scope.uid, settings, "/mcp", "abridge-delegation", installation_id=binding.installation_id, revision=binding.revision
    )


async def wake_registered_browser(context, device_id: str, *, settings: AbridgeConnection) -> bool:
    """aBridge session_open 前唤醒本人已登记的休眠浏览器，复用现有绑定，不登记、不换绑。

    仅当登记设备与请求的精确 device_id 一致时执行。未登记、其他设备、凭据未兑换返回
    False，调用方照常开启会话，由 aBridge 自行裁决；撤销与暂停如实抛出。进入唤醒锁后
    复核绑定、VM 身份与 APP 租约再决定是否启动，重复调用不会触发第二次启动。
    锁竞争、换代、租约失效与来宾失败均抛领域错误；事务锁随 session 退出自动释放，
    下一次 session_open 可安全重试。
    """
    scope = getattr(context, "actor_scope", None)
    if scope is None or not isinstance(device_id, str) or not device_id:
        return False
    if scope.app_id is not None and (not context.run_id or not context.worker_id):
        return False
    if not _managed_origin_allowed(settings):
        return False
    provider = get_sandbox_provider()
    if provider.backend != "cube":
        return False
    # 先无副作用地确认目标就是本人登记的浏览器，普通设备与其他会话不触达锁与 VM。
    target = await _read_target_binding(scope, settings, device_id)
    if target is None:
        return False
    async with pg_manager.get_async_session_context() as db:
        # APP 与委托签发同源：Run 租约或授权已失效时在加锁和 VM 副作用之前拒绝。
        if scope.app_id is not None:
            await _wake_app_lease(db, scope, context.run_id, context.worker_id)
        else:
            await _require_actor(db, scope)
    async with _wake_lock(scope.uid) as locked:
        if not locked:
            raise StateConflictError("另一唤醒正在进行，请稍后重试 session_open", code="abridge_browser_wake_busy")
        # 入锁后复读绑定与 VM，避免与并发唤醒或换绑重复启动来宾浏览器。
        binding = await _read_target_binding(scope, settings, device_id)
        if binding is None or binding.identity != target.identity:
            raise StateConflictError("沙盒浏览器绑定已丢失，请重新连接后再打开会话", code="abridge_managed_browser_binding_missing")
        sandbox = await _registered(scope)
        if sandbox is None:
            raise StateConflictError("请先登记当前用户的托管浏览器", code="abridge_managed_browser_binding_missing")
        if sandbox.state == "failed":
            raise StateConflictError("请先连接当前用户的托管浏览器", code="abridge_managed_browser_binding_missing")
        if binding.installation_id != hashlib.sha256(sandbox.sandbox_id.encode()).hexdigest():
            raise StateConflictError("沙盒浏览器绑定已丢失，请重新连接后再打开会话", code="abridge_managed_browser_binding_missing")
        if not await _wake_needed(provider, scope, sandbox, settings, binding):
            return True
        if scope.app_id is not None:
            async with pg_manager.get_async_session_context() as db:
                await _wake_app_lease(db, scope, context.run_id, context.worker_id)
        await _installation_access(scope, settings, instance=sandbox.identity)
        owner = sandbox_run_owner.set((context.run_id, context.worker_id)) if context.run_id and context.worker_id else None
        try:
            await asyncio.to_thread(provider.prepare_instance, scope.uid, expected=sandbox.identity)
            guest = await browser_status(provider, scope.uid, sandbox.generation)
            if not guest.matches(binding, settings):
                raise PermissionDeniedError("沙盒浏览器绑定已丢失，请重新连接", code="abridge_managed_browser_binding_missing")
            guest.require_unpaused()
            if guest.status != "running" or not guest.connected:
                await _installation_access(scope, settings, instance=sandbox.identity)
                await start_browser(provider, scope.uid, sandbox.generation, settings, binding, token=None)
            # 暂停前的 WebSocket 可能到下一次心跳才被发现已关闭，再由扩展重新连接。
            if not await _wait_browser_online(provider, scope, sandbox.identity, settings, binding, timeout=16):
                message = "沙盒浏览器仍未上线，请稍后重试 session_open 或重新连接浏览器"
                raise StateConflictError(message, code="abridge_managed_browser_offline")
            return True
        except StateConflictError as exc:
            if exc.code == "lease_lost":
                raise PermissionDeniedError("托管浏览器执行租约已失效") from exc
            raise
        finally:
            if owner is not None:
                sandbox_run_owner.reset(owner)


async def _read_target_binding(scope: ActorScope, settings: AbridgeConnection, device_id: str) -> BrowserBinding | None:
    """读取与 session_open 目标完全一致的已兑换登记；未登记或其他设备返回 None，撤销与暂停如实抛出。"""
    try:
        binding = await read_binding(scope, settings)
    except StateConflictError as exc:
        # 上游未启用托管浏览器时没有可唤醒的登记设备，与未登记同样直通。
        if exc.code == "abridge_managed_browser_upstream_disabled":
            return None
        raise
    if binding is None or binding.device_id != device_id or not binding.key_issued:
        return None
    binding.require_available()
    return binding


async def _wake_app_lease(db, scope: ActorScope, run_id: str, worker_id: str) -> None:
    """只读复核当前 APP Run、Key 与租约仍有效，不产生任何 VM 副作用。"""
    run = await AgentRunRepository(db).get_run_for_user(run_id, scope.uid)
    if (
        run is None
        or (run.app_id, run.api_key_id) != (scope.app_id, scope.api_key_id)
        or run.status != "running"
        or not worker_id
        or run.worker_id != worker_id
        or run.lease_expires_at is None
        or run.lease_expires_at <= utc_now()
    ):
        raise PermissionDeniedError("托管浏览器需要当前执行身份和有效运行租约")


async def _wake_needed(
    provider, scope: ActorScope, sandbox: RegisteredSandbox, settings: AbridgeConnection, binding: BrowserBinding
) -> bool:
    """两端共同确认离线才执行唤醒；VM 过渡态导致的来宾拒绝按需要唤醒处理，交给临界区重试。"""
    if binding.status != "online":
        return True
    if sandbox.state != "running":
        return True
    try:
        guest = await browser_status(provider, scope.uid, sandbox.generation)
    except StateConflictError:
        return True
    guest.require_unpaused()
    return not guest.ready(binding, settings)


async def _registered(scope: ActorScope) -> RegisteredSandbox | None:
    """读取本人登记的 VM，不创建、不唤醒。"""
    async with pg_manager.get_async_session_context() as db:
        return await registered_sandbox(db, scope.uid)


@asynccontextmanager
async def _wake_lock(uid: str) -> AsyncIterator[bool]:
    """浏览器唤醒专用的 PG 事务级 advisory 锁，与 Cube 生命周期用户锁互不影响。

    锁生命周期即 db session 的事务：启动失败、异常与任务取消随 session 回滚自动释放，
    连接归还池后同样失效，下一次 session_open 可安全重试。
    """
    async with pg_manager.get_async_session_context() as db:
        await db.begin()
        locked = bool(
            await db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": browser_wake_lock_key(uid)})
        )
        try:
            yield locked
        finally:
            await db.rollback()


async def _provision(scope: ActorScope) -> ManagedBrowserStatus:
    """使用 aBridge 登记当前来宾，并核对同一绑定的本地和远端状态。"""
    settings, _ = await _installation_access(scope)

    provider = get_sandbox_provider()
    if provider.backend != "cube":
        raise StateConflictError("aBridge 托管浏览器需要 Cube 沙盒", code="abridge_managed_browser_requires_cube")
    binding = await read_binding(scope, settings)
    if binding is not None:
        binding.require_available()
    await _installation_access(scope, settings)
    try:
        instance = await asyncio.to_thread(provider.prepare_instance, scope.uid)
    except StateConflictError as exc:
        if scope.app_id and exc.code == "sandbox_unavailable":
            raise StateConflictError("当前 APP 终端用户的运行环境异常，请联系部署管理员恢复", code=exc.code) from None
        raise
    generation, sandbox_id = instance
    installation = hashlib.sha256(sandbox_id.encode()).hexdigest()

    # 登记接口按预检版本比较并交换，准备 VM 期间发生换绑会返回冲突。
    await require_browser_client(provider, scope.uid, generation)
    guest = await browser_status(provider, scope.uid, generation)
    guest.require_unpaused()
    if (
        scope.app_id is None
        and binding is not None
        and binding.key_issued
        and binding.installation_id == installation
        and not guest.matches(binding, settings)
    ):
        raise StateConflictError(
            "当前实例与个人登记不一致。请核对设备归属，确认绑定丢失后在 aBridge 重新生成该设备凭据再连接",
            code="abridge_managed_browser_binding_changed",
        )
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

    if guest.status != "running" or not guest.connected or not guest.matches(binding, settings):
        await _installation_access(scope, settings, instance=instance)
        await start_browser(provider, scope.uid, generation, settings, binding, token=binding.bootstrap_token)
    ready = await _wait_browser_online(provider, scope, instance, settings, binding)
    await _installation_access(scope, settings, instance=instance)
    return ManagedBrowserStatus(device_id=binding.device_id, status="ready" if ready else "connecting")


async def _wait_browser_online(
    provider, scope: ActorScope, instance: tuple[int, str], settings: AbridgeConnection, binding: BrowserBinding, *, timeout: float = 4
) -> bool:
    """以内外两端对同一设备和版本的确认判定就绪。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        current = await read_binding(scope, settings)
        if current is None or current.identity != binding.identity:
            raise StateConflictError("aBridge 托管浏览器登记已改变，请重试", code="abridge_managed_browser_stale")
        current.require_available()
        if current.key_issued and current.status == "online":
            guest = await browser_status(provider, scope.uid, instance[0])
            guest.require_unpaused()
            if guest.ready(current, settings):
                return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.5)


async def _app_run_sandbox(scope: ActorScope, run_id: str, worker_id: str, settings: AbridgeConnection) -> RegisteredSandbox:
    """从当前 Run 复核执行身份、APP 权限及绑定的 VM，在签发前再次读取。"""
    async with pg_manager.get_async_session_context() as db:
        run = await AgentRunRepository(db).get_run_for_user(run_id, scope.uid)
        if (
            not scope.app_id
            or scope.api_key_id is None
            or run is None
            or (run.app_id, run.api_key_id) != (scope.app_id, scope.api_key_id)
            or run.status != "running"
            or not worker_id
            or run.worker_id != worker_id
            or run.lease_expires_at is None
            or run.lease_expires_at <= utc_now()
        ):
            raise PermissionDeniedError("托管浏览器需要当前执行身份和有效运行租约")
        await _authorized_settings(db, scope, settings)
        if get_sandbox_provider().backend != "cube":
            raise PermissionDeniedError("当前运行环境不支持 Cube 托管浏览器", code="abridge_managed_browser_requires_cube")
        sandbox = await registered_sandbox(db, scope.uid)
        if sandbox is None:
            raise StateConflictError("请先登记当前用户的托管浏览器", code="abridge_managed_browser_binding_missing")
        return sandbox


async def _require_actor(db, scope: ActorScope) -> User:
    """复核登录用户，或有效的 APP 所属用户及当前 Key。"""
    users = UserRepository(db)
    actor = await users.get_by_uid(scope.uid)
    if actor is None or actor.is_deleted or actor.is_login_locked():
        raise PermissionDeniedError("托管浏览器用户不可用")
    if actor.user_kind == "human" and scope.app_id is None and scope.api_key_id is None:
        return actor
    return await require_live_app_actor(db, uid=scope.uid, app_id=scope.app_id, api_key_id=scope.api_key_id)


async def _installation_access(
    scope: ActorScope, expected: AbridgeConnection | None = None, *, instance: tuple[int, str] | None = None
) -> tuple[AbridgeConnection, str]:
    """读取当前授权和部署配置，后续调用可同时核对已选配置及 VM。"""
    async with pg_manager.get_async_session_context() as db:
        current, username = await _authorized_settings(db, scope, expected)
        if instance is not None:
            sandbox = await registered_sandbox(db, scope.uid)
            if sandbox is None or sandbox.identity != instance:
                raise StateConflictError("运行环境已替换，请重试", code="sandbox_changed")
        return current, username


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
