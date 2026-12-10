"""本人 Cube 浏览器查看网关；guest 拥有连接身份、租约及 RFB 输入裁决。"""

import asyncio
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
from yuxi.modules.sandbox.cube.guest import GUEST_ACCOUNT, GUEST_PYTHON
from yuxi.modules.sandbox.environment import get_sandbox_provider
from yuxi.modules.sandbox.repositories.environments import registered_sandbox
from yuxi.shared.errors import DomainError, PermissionDeniedError, StateConflictError, UpstreamError

MAX_FRAME_BYTES = 1024 * 1024
# guest 心跳、状态查询与端点读取的单次窗口。
REVALIDATE_SECONDS = 5
GUEST_TIMEOUT_SECONDS = 4
# 握手要串行执行授权、运行时状态与连接三次调用，慢环境不能因此拒绝观看。
HANDSHAKE_SECONDS = 20
# 单次续租失败先重试；guest 的十五秒租约仍在每次输入前裁决。
RENEWAL_RETRIES = 2
# 接管入口的状态探测在 VM 繁忙时可能慢于心跳窗口，临时不可用先重试。
PROBE_SECONDS = 10
PROBE_RETRIES = 2
RUNTIME_PROGRAM = "/opt/yuxi-browser/browser_runtime.py"
VIEW_PROGRAM = "/opt/yuxi-browser/browser_view.py"
# websockets 的 DEBUG 日志包含握手凭据和帧内容，此私有连接不能使用进程日志配置。
_WIRE_LOGGER = logging.Logger(__name__ + ".wire")
_WIRE_LOGGER.disabled = True


class BrowserViewState(BaseModel):
    """guest 输入租约；mode 是线协议，human 只启用人工输入，不暂停自动化。"""

    model_config = ConfigDict(strict=True)

    instance_id: str = Field(min_length=1, max_length=160)
    connection_id: str = Field(min_length=1, max_length=160)
    mode: Literal["agent", "human"]


class BrowserViewGoneError(StateConflictError):
    """连接、实例或查看组件已消失，来宾租约不再可能持有输入。"""


class _ConnectedView(BrowserViewState):
    """一次性 guest 票据只供内部握手使用。"""

    token: str = Field(min_length=1, max_length=4096, pattern=r"^[A-Za-z0-9_-]+$", repr=False, exclude=True)


@dataclass(frozen=True)
class BrowserViewIdentity:
    """打开时固定用户和 VM，目标由服务端选择。"""

    uid: str
    sandbox: tuple[int, str]


class CubeBrowserStatus(BaseModel):
    """Cube 自己拥有的 Chromium 运行状态。"""

    status: Literal["ready", "not_connected", "offline", "unavailable"]


async def browser_status(uid: str) -> CubeBrowserStatus:
    """读取 VM 和本地 Chromium 状态，查看状态不唤醒 VM。"""
    provider = get_sandbox_provider()
    if provider.backend != "cube":
        return CubeBrowserStatus(status="unavailable")
    async with pg_manager.get_async_session_context() as db:
        sandbox = await registered_sandbox(db, uid)
    if sandbox is None:
        return CubeBrowserStatus(status="not_connected")
    if sandbox.state != "running":
        return CubeBrowserStatus(status="offline")
    try:
        return await _runtime(provider, BrowserViewIdentity(uid, sandbox.identity), "status")
    except BrowserViewGoneError:
        return CubeBrowserStatus(status="unavailable")


async def start_browser(uid: str) -> CubeBrowserStatus:
    """显式启动或恢复本人 Cube 的同一个本地 Chromium。"""
    provider = get_sandbox_provider()
    if provider.backend != "cube":
        raise StateConflictError("沙盒浏览器需要 Cube 运行环境", code="browser_view_requires_cube")
    instance = await asyncio.to_thread(provider.prepare_instance, uid)
    return await _runtime(provider, BrowserViewIdentity(uid, instance), "start")


async def read_browser_identity(uid: str) -> BrowserViewIdentity:
    """从 PostgreSQL 固定当前运行实例，人工通道不读取 aBridge 设备。"""
    if get_sandbox_provider().backend != "cube":
        raise StateConflictError("浏览器查看需要 Cube 运行环境", code="browser_view_requires_cube")
    async with pg_manager.get_async_session_context() as db:
        sandbox = await registered_sandbox(db, uid)
    if sandbox is None or sandbox.state != "running":
        raise BrowserViewGoneError("请先连接本人的沙盒浏览器", code="browser_view_not_ready")
    return BrowserViewIdentity(uid, sandbox.identity)


async def require_started_browser(uid: str) -> BrowserViewIdentity:
    """仅向实际已启动的浏览器发布接管请求。"""
    identity = await read_browser_identity(uid)
    state = await _probe(get_sandbox_provider(), identity)
    if state.status != "ready":
        raise StateConflictError("请先启动 Cube 浏览器", code="browser_view_not_ready")
    return identity


async def _probe(provider, identity: BrowserViewIdentity) -> CubeBrowserStatus:
    """接管入口的启动状态探测；临时不可用先重试，冲突与权限错误立即失败。"""
    failures = 0
    while True:
        try:
            return await _runtime(provider, identity, "status", timeout=PROBE_SECONDS)
        except (TimeoutError, UpstreamError):
            failures += 1
            if failures > PROBE_RETRIES:
                raise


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
    authorize = authorize or read_browser_identity
    async with asyncio.timeout(HANDSHAKE_SECONDS):
        identity = await authorize(uid)
        if (await _runtime(provider, identity, "status")).status != "ready":
            raise StateConflictError("请先启动 Cube 浏览器", code="browser_view_not_ready")
        state = await _guest(provider, identity, "connect")
    try:
        async with asyncio.timeout(HANDSHAKE_SECONDS):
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
            async with asyncio.timeout(HANDSHAKE_SECONDS):
                current = await _renew(provider, identity, state, reauthenticate)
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
                """在每次续租前重查身份和实例；身份或状态变化立即断流。"""
                failures = 0
                while True:
                    await asyncio.sleep(REVALIDATE_SECONDS / 2)
                    try:
                        async with asyncio.timeout(REVALIDATE_SECONDS):
                            await _renew(provider, identity, state, reauthenticate)
                        failures = 0
                    except (TimeoutError, UpstreamError):
                        failures += 1
                        if failures > RENEWAL_RETRIES:
                            raise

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
        # 断流撤销当前连接的键鼠，异常时由 guest 的十五秒租约失效收口。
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
        async with asyncio.timeout(HANDSHAKE_SECONDS):
            identity = await (authorize or read_browser_identity)(uid)
            return await _guest(get_sandbox_provider(), identity, action, expected)
    except TimeoutError:
        raise UpstreamError("浏览器查看服务暂时不可用", code="browser_view_unavailable") from None


async def _renew(provider, identity: BrowserViewIdentity, state: BrowserViewState, reauthenticate) -> BrowserViewState:
    """JWT 或接管授权失效时，即使连接仍活着也不续租。"""
    if await reauthenticate() != identity.uid:
        raise PermissionDeniedError("浏览器查看登录身份已改变", code="browser_view_forbidden")
    return await _guest(provider, identity, "heartbeat", state)


async def _runtime(
    provider, identity: BrowserViewIdentity, action: Literal["start", "status"], timeout: int = GUEST_TIMEOUT_SECONDS
) -> CubeBrowserStatus:
    """对固定实例的专用账号执行已安装的生命周期入口。"""
    options = dict(user=GUEST_ACCOUNT, command=GUEST_PYTHON, arguments=["-I", RUNTIME_PROGRAM, action])
    if action == "start":
        code, output = await asyncio.to_thread(
            provider.run_guest_program, identity.uid, identity.sandbox[0], timeout=67, touch_idle=True, **options
        )
    else:
        code, output = await asyncio.to_thread(
            provider.run_on_running_instance,
            identity.uid,
            identity.sandbox,
            timeout=timeout,
            stdin_data=b"",
            touch_idle=False,
            **options,
        )
    if code in {2, 127} and not output.strip():
        raise BrowserViewGoneError("运行环境需要升级 Cube 浏览器组件", code="browser_view_upgrade_required")
    try:
        if code == 0:
            return CubeBrowserStatus.model_validate_json(output)
    except ValueError:
        pass
    raise UpstreamError("未确认 Cube 浏览器状态", code="browser_view_unavailable")


async def _guest(provider, identity: BrowserViewIdentity, action: str, expected: BrowserViewState | None = None) -> BrowserViewState:
    """只对固定运行实例发送私有查看 IPC，响应按白名单投影。"""
    request = {"action": action}
    if expected is not None:
        request.update(instance_id=expected.instance_id, connection_id=expected.connection_id)
    code, output = await asyncio.to_thread(
        provider.run_on_running_instance,
        identity.uid,
        identity.sandbox,
        user=GUEST_ACCOUNT,
        command=GUEST_PYTHON,
        arguments=["-I", VIEW_PROGRAM, "request"],
        stdin_data=json.dumps(request).encode() + b"\n",
        timeout=GUEST_TIMEOUT_SECONDS,
        touch_idle=action in {"connect", "heartbeat"},
    )
    if code in {2, 127} and not output.strip():
        raise BrowserViewGoneError("运行环境需要升级浏览器查看组件", code="browser_view_upgrade_required")
    try:
        payload = json.loads(output)
        if not isinstance(payload, dict):
            raise ValueError
        if code == 0:
            response = (_ConnectedView if action == "connect" else BrowserViewState).model_validate(payload)
            if expected is not None and (response.instance_id, response.connection_id) != (expected.instance_id, expected.connection_id):
                raise BrowserViewGoneError("浏览器查看连接已失效", code="browser_view_changed")
            return response
        error = payload.get("error")
        # 旧部署 guest 使用 string error；仅在此解码边界兼容，不扩散到应用协议。
        error_code = error.get("code") if isinstance(error, dict) else error
        if error_code in {"stale_instance", "stale_connection", "connection_not_found"}:
            raise BrowserViewGoneError("浏览器查看连接已失效，请重新打开", code="browser_view_changed")
        if error_code == "browser_not_started":
            raise BrowserViewGoneError("请先连接本人的沙盒浏览器", code="browser_view_not_ready")
    except (ValueError, TypeError):
        pass
    raise UpstreamError("浏览器查看服务未确认操作结果", code="browser_view_unavailable")
