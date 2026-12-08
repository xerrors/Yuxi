"""本人 Cube 浏览器查看网关；guest 拥有连接身份、租约及 RFB 输入裁决。"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.sandbox.environment import get_sandbox_provider
from yuxi.modules.sandbox.repositories.environments import registered_sandbox
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.plugins.abridge.browser_enrollment import read_binding
from yuxi.modules.extensions.plugins.abridge.managed_browser import managed_view_registration
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection, connection_settings
from yuxi.modules.extensions.plugins.abridge.service import personal_devices
from yuxi.shared.errors import DomainError, PermissionDeniedError, StateConflictError, UpstreamError

MAX_FRAME_BYTES = 1024 * 1024
# guest 心跳、状态查询与端点读取的单次窗口。
REVALIDATE_SECONDS = 5
# 完整授权包含 aBridge 登记与设备列表读取，按上游十五秒超时留出余量。
AUTHORIZE_SECONDS = 20
# 接管与交还必须容纳 guest 的三十五秒交接预算，并叠加完整授权。
HANDOFF_SECONDS = AUTHORIZE_SECONDS + 45
# 每四次续租（约十秒）复查一次设备授权，其余续租只核对登录身份与 guest 现状。
GRANT_RECHECK_EVERY = 4
GUEST_TIMEOUT_SECONDS = 4
HANDOFF_GUEST_TIMEOUT_SECONDS = 45
VIEW_PROGRAM = "/opt/yuxi-managed-browser/browser_view.py"
# websockets 的 DEBUG 日志包含握手凭据和帧内容，此私有连接不能使用进程日志配置。
_WIRE_LOGGER = logging.Logger(__name__ + ".wire")
_WIRE_LOGGER.disabled = True


class BrowserViewState(BaseModel):
    """浏览器只能取得 guest 连接身份与当前控制模式。"""

    model_config = ConfigDict(strict=True)

    instance_id: str = Field(min_length=1, max_length=160)
    connection_id: str = Field(min_length=1, max_length=160)
    mode: Literal["agent", "requesting", "human"]


class _ConnectedView(BrowserViewState):
    """一次性 guest 票据只供内部握手使用。"""

    token: str = Field(min_length=1, max_length=4096, pattern=r"^[A-Za-z0-9_-]+$", repr=False, exclude=True)


@dataclass(frozen=True)
class BrowserViewIdentity:
    """打开时固定用户、VM、部署和设备授权版本，不由客户端选择。"""

    uid: str
    sandbox: tuple[int, str]
    settings: AbridgeConnection
    device_id: str
    revision: int


async def stream_browser_view(
    uid: str,
    *,
    reauthenticate: Callable[[], Awaitable[str]],
    ready: Callable[[dict], Awaitable[None]],
    receive: Callable[[], Awaitable[bytes]],
    send: Callable[[bytes], Awaitable[None]],
    authorize: Callable[..., Awaitable[BrowserViewIdentity]] | None = None,
) -> None:
    """建立私有连接，限量转发二进制，并在授权窗口内续租或断流。"""
    provider = get_sandbox_provider()
    authorize = authorize or authorize_browser_view
    async with asyncio.timeout(AUTHORIZE_SECONDS):
        identity = await authorize(uid)
        state = await _guest(provider, identity, "connect")
    try:
        async with asyncio.timeout(REVALIDATE_SECONDS):
            endpoint = await asyncio.to_thread(provider.browser_view_endpoint, uid, expected=identity.sandbox)
        endpoint["additional_headers"] = {**endpoint["additional_headers"], "Authorization": "Bearer " + state.token}
        async with connect(
            **endpoint,
            proxy=None,
            open_timeout=REVALIDATE_SECONDS,
            close_timeout=1,
            max_size=MAX_FRAME_BYTES,
            max_queue=4,
            write_limit=65536,
            compression=None,
            logger=_WIRE_LOGGER,
        ) as upstream:
            # 握手可能耗时，向浏览器宣告 ready 前重新核对完整授权和 guest 实例。
            async with asyncio.timeout(AUTHORIZE_SECONDS):
                current = await _renew(provider, identity, state, reauthenticate, authorize=authorize)
            await ready(current.model_dump())

            async def client_to_guest():
                """有背压地转发客户端二进制，不解释 RFB 内容。"""
                while True:
                    data = await receive()
                    if not isinstance(data, bytes) or len(data) > MAX_FRAME_BYTES:
                        raise StateConflictError("浏览器查看数据帧无效", code="browser_view_invalid_frame")
                    await upstream.send(data)

            async def guest_to_client():
                """只转发有界二进制；guest 关闭立即终止另一方向。"""
                async for data in upstream:
                    if not isinstance(data, bytes) or len(data) > MAX_FRAME_BYTES:
                        raise UpstreamError("浏览器查看服务协议异常", code="browser_view_unavailable")
                    await send(data)

            async def renew_lease():
                """半窗口开始续租并定期复查设备授权；预算内失败即关闭，绝不无限延长旧授权。"""
                renewals = 0
                while True:
                    renewals += 1
                    recheck = renewals % GRANT_RECHECK_EVERY == 0
                    async with asyncio.timeout(AUTHORIZE_SECONDS if recheck else REVALIDATE_SECONDS):
                        await asyncio.sleep(REVALIDATE_SECONDS / 2)
                        await _renew(provider, identity, state, reauthenticate, recheck_grant=recheck, authorize=authorize)

            tasks = [asyncio.create_task(job()) for job in (client_to_guest, guest_to_client, renew_lease)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except ConnectionClosed:
        return
    except (OSError, WebSocketException, TimeoutError):
        raise UpstreamError("浏览器查看服务暂时不可用", code="browser_view_unavailable") from None
    finally:
        # 断流只删除本连接，不替用户释放 human；异常时由 guest 的十五秒租约失效收口。
        with suppress(DomainError, TimeoutError):
            async with asyncio.timeout(REVALIDATE_SECONDS):
                await _guest(provider, identity, "disconnect", state)


async def control_browser_view(
    uid: str,
    instance_id: str,
    connection_id: str,
    action: Literal["status", "takeover", "release"],
    *,
    authorize: Callable[..., Awaitable[BrowserViewIdentity]] | None = None,
) -> BrowserViewState:
    """控制请求只能操作 guest 已有的连接，不能创建会话或指定目标 VM。"""
    expected = BrowserViewState(instance_id=instance_id, connection_id=connection_id, mode="agent")
    try:
        if action == "status":
            # 状态轮询只核对本人登记与当前绑定；设备授权由接管、交还和观看流定期复查。
            async with asyncio.timeout(REVALIDATE_SECONDS):
                identity = await (authorize or bound_identity)(uid)
                return await _guest(get_sandbox_provider(), identity, action, expected)
        async with asyncio.timeout(HANDOFF_SECONDS):
            identity = await (authorize or authorize_browser_view)(uid)
            return await _guest(get_sandbox_provider(), identity, action, expected)
    except TimeoutError:
        raise UpstreamError("浏览器查看服务暂时不可用", code="browser_view_unavailable") from None


async def authorize_browser_view(uid: str, expected: BrowserViewIdentity | None = None) -> BrowserViewIdentity:
    """在本人登记之上复核当前设备授权；未知能力或绑定不完整时拒绝。"""
    identity = await bound_identity(uid)
    granted = await personal_devices(uid)
    if granted.get("state") != "ready" or not any(
        device["id"] == identity.device_id
        and device["status"] == "online"
        and not device.get("paused", False)
        and "browser" in device.get("capabilities", [])
        for device in granted.get("devices", [])
    ):
        raise PermissionDeniedError("当前浏览器设备未获授权", code="browser_view_forbidden")
    if expected is not None and identity != expected:
        raise StateConflictError("浏览器绑定或运行环境已改变", code="browser_view_changed")
    return identity


async def bound_identity(uid: str) -> BrowserViewIdentity:
    """从当前登记与本人绑定选择唯一 Cube；未知能力或绑定不完整时拒绝。"""
    if get_sandbox_provider().backend != "cube":
        raise StateConflictError("浏览器查看需要 Cube 运行环境", code="browser_view_requires_cube")
    async with pg_manager.get_async_session_context() as db:
        sandbox = await registered_sandbox(db, uid)
        settings = await connection_settings(db)
    if sandbox is None or sandbox.state != "running":
        raise StateConflictError("请先连接本人的沙盒浏览器", code="browser_view_not_ready")
    if not settings.configured:
        raise StateConflictError("aBridge 未配置", code="browser_view_not_ready")
    return await _bound_view(ActorScope(uid=uid, app_id=None), settings, sandbox)


async def managed_view_identity(scope: ActorScope) -> BrowserViewIdentity:
    """按 APP Key 作用域校验托管浏览器登记。"""
    async with pg_manager.get_async_session_context() as db:
        settings, sandbox = await managed_view_registration(db, scope)
    return await _bound_view(scope, settings, sandbox)


async def _bound_view(scope: ActorScope, settings: AbridgeConnection, sandbox) -> BrowserViewIdentity:
    """核对当前运行实例对应已登记、在线且未暂停的浏览器。"""
    binding = await read_binding(scope, settings)
    if binding is None:
        raise StateConflictError("请先连接本人的沙盒浏览器", code="browser_view_not_ready")
    binding.require_available()
    if (
        binding.status != "online"
        or not binding.key_issued
        or binding.installation_id != hashlib.sha256(sandbox.sandbox_id.encode()).hexdigest()
    ):
        raise StateConflictError("当前浏览器绑定未就绪", code="browser_view_not_ready")
    return BrowserViewIdentity(scope.uid, sandbox.identity, settings, binding.device_id, binding.revision)


async def _renew(
    provider,
    identity: BrowserViewIdentity,
    state: BrowserViewState,
    reauthenticate,
    *,
    recheck_grant: bool = True,
    authorize=None,
):
    """JWT 撤销、设备撤权和实例更替都必须先于 guest 续租确认。"""
    if await reauthenticate() != identity.uid:
        raise PermissionDeniedError("浏览器查看登录身份已改变", code="browser_view_forbidden")
    if recheck_grant:
        await (authorize or authorize_browser_view)(identity.uid, expected=identity)
    try:
        return await _guest(provider, identity, "heartbeat", state)
    except StateConflictError as exc:
        if exc.code != "browser_view_changed":
            raise
        # 交接可在心跳等待扩展时改变输入代次。同一连接再验一次，旧实例或旧连接仍会被拒绝。
        return await _guest(provider, identity, "heartbeat", state)


async def _guest(provider, identity: BrowserViewIdentity, action: str, expected: BrowserViewState | None = None) -> BrowserViewState:
    """仅用固定程序和私有 stdin 发送绑定元组，响应按白名单投影。"""
    request = {
        "binding": {
            "device_id": identity.device_id,
            "revision": identity.revision,
            "browser_origin": identity.settings.public_origin,
        },
        "action": action,
    }
    if expected is not None:
        request.update(instance_id=expected.instance_id, connection_id=expected.connection_id)
    options = dict(
        user="managed-browser",
        command="/usr/local/bin/python3",
        arguments=["-I", VIEW_PROGRAM, "request"],
        stdin_data=json.dumps(request).encode() + b"\n",
    )
    if action in {"takeover", "release"}:
        code, output = await _retry_sandbox_busy(
            provider.run_guest_program, identity.uid, identity.sandbox[0], timeout=HANDOFF_GUEST_TIMEOUT_SECONDS, **options
        )
    else:
        code, output = await asyncio.to_thread(
            provider.run_browser_view_program,
            identity.uid,
            identity.sandbox,
            timeout=GUEST_TIMEOUT_SECONDS,
            touch_idle=action in {"connect", "heartbeat"},
            **options,
        )
    if code in {2, 127} and not output.strip():
        raise StateConflictError("运行环境需要升级浏览器查看组件", code="browser_view_upgrade_required")
    try:
        payload = json.loads(output)
        if not isinstance(payload, dict):
            raise ValueError
        if code == 0:
            response = (_ConnectedView if action == "connect" else BrowserViewState).model_validate(payload)
            if expected is not None and (response.instance_id, response.connection_id) != (expected.instance_id, expected.connection_id):
                raise StateConflictError("浏览器查看连接已失效", code="browser_view_changed")
            return response
        error = payload.get("error")
        error_code = error.get("code") if isinstance(error, dict) else error
        if error_code in {"stale_instance", "stale_connection", "stale_binding", "connection_not_found"}:
            raise StateConflictError("浏览器查看连接或绑定已失效，请重新打开", code="browser_view_changed")
        if error_code == "handoff_unconfirmed":
            raise StateConflictError("浏览器交接未确认，请重新接管或稍后重试", code="browser_view_handoff_unconfirmed")
    except (ValueError, TypeError):
        pass
    raise UpstreamError("浏览器查看服务未确认操作结果", code="browser_view_unavailable")


async def _retry_sandbox_busy(operation, *args, **kwargs):
    """仅重试尚未取得生命周期锁的调用，始终服从调用方原有授权截止时间。"""
    for attempt in range(25):
        try:
            return await asyncio.to_thread(operation, *args, **kwargs)
        except StateConflictError as exc:
            # provider 在 guest 副作用前抛出 busy；执行未确认或 guest 返回的错误不能重放。
            if exc.code != "sandbox_busy" or attempt == 24:
                raise
        await asyncio.sleep(0.1)
