"""托管浏览器的固定来宾操作。内部令牌由 Runner 统一校验。"""

from contextlib import contextmanager

from fastapi import APIRouter, Request
from pydantic import Field

from yuxi.modules.abridge.integrations.sandbox.browser_guest import Handoff, verified_status
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest, browser_identity
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider, installation_id
from yuxi.modules.sandbox.timeouts import BROWSER_START, BROWSER_STATUS
from yuxi.shared.errors import StateConflictError, UpstreamError

router = APIRouter(prefix="/v1/browser")
_SHARED = "/opt/yuxi-browser/browser_abridge.py"
_CLIENT = "/opt/yuxi-managed-browser/abridge-client-browser"


class RestoreBrowser(BrowserRequest):
    """会话打开只能恢复原实例，即使直连请求没有 Run 身份。"""

    online: bool = Field(strict=True)


class StartBrowser(BrowserRequest):
    """启动必须绑定先前确认的同一实例。"""

    handoff: Handoff


def _provider(request: Request) -> CubeSandboxProvider:
    """只在已经支持浏览器的后端提供专用命令。"""
    provider = request.app.state.provider
    if not isinstance(provider, CubeSandboxProvider):
        raise StateConflictError("当前沙盒不支持托管浏览器", code="abridge_managed_browser_requires_cube")
    return provider


def _instance(uid: str, generation: int, sandbox_id: str, state: str) -> BrowserInstance:
    """保留原安装摘要的兼容性，代次和内部 ID 留在 Runner。"""
    return BrowserInstance(
        identity=browser_identity(uid, generation, sandbox_id),
        installation_id=installation_id(sandbox_id),
        state=state,
    )


def _target(provider, body: BrowserRequest) -> tuple[int, str]:
    """先核对安装身份，执行时在用户锁内再次核验代次和租约。"""
    row = provider.repository.registered_sandbox(body.uid)
    if not row or not row["sandbox_id"] or _instance(body.uid, **row).identity != body.identity:
        raise StateConflictError("运行环境已替换，请重试", code="sandbox_changed")
    return row["generation"], row["sandbox_id"]


@router.get("")
def inspect_browser(request: Request, uid: str) -> dict:
    """只读安装快照，不创建、唤醒或执行程序。"""
    row = _provider(request).repository.registered_sandbox(uid)
    return {"instance": _instance(uid, **row) if row and row["sandbox_id"] else None}


@contextmanager
def _retry_after_contention(provider: CubeSandboxProvider, uid: str):
    """锁竞争时只等待，不带着等待前的外部授权执行恢复。"""
    try:
        yield
    except StateConflictError as exc:
        if exc.code != "sandbox_busy":
            raise
        with provider.repository.user_lock(uid, timeout=15):
            pass
        raise


@router.post("/restore")
def restore_browser(request: Request, body: RestoreBrowser) -> dict:
    """在线时也要与暂停互斥。仅冷恢复需要进入原 VM 读取绑定。"""
    provider = _provider(request)
    expected = _target(provider, body)
    with _retry_after_contention(provider, body.uid):
        check_guest = provider.restore_external_session(body.uid, expected=expected, owner=body.owner, online=body.online)
        return {"guest": _client(request, body) if check_guest else None}


@router.post("/status")
def browser_status(request: Request, body: BrowserRequest) -> dict:
    """回读已运行实例的绑定状态，不续期。"""
    return _client(request, body)


@router.post("/start")
def start_browser(request: Request, body: StartBrowser) -> dict:
    """Worker 只能恢复已有绑定，不能换发或交接密钥。"""
    if body.owner and body.handoff.bootstrap_token:
        raise StateConflictError("运行中不能换绑浏览器", code="sandbox_changed")
    if body.handoff.bootstrap_token:
        return _client(request, body, body.handoff)
    with _retry_after_contention(_provider(request), body.uid):
        return _client(request, body, body.handoff)


def _client(request: Request, body: BrowserRequest, handoff: Handoff | None = None) -> dict:
    """只允许镜像发布的固定程序和参数，失败时不返回来宾原始输出。"""
    provider = _provider(request)
    generation, _ = _target(provider, body)
    # 旧模板继续使用原有绑定。共享模板交接失败时禁止退回另一套浏览器。
    probe, _ = provider.run_guest_program(
        body.uid, generation, owner=body.owner, user="user", command="/usr/bin/test", arguments=["-f", _SHARED], timeout=4
    )
    if probe not in (0, 1):
        raise UpstreamError("无法确认浏览器组件", code="sandbox_service_unavailable")
    shared = probe == 0
    try:
        code, output = provider.run_guest_program(
            body.uid,
            generation,
            owner=body.owner,
            user="yuxi-browser" if shared else "managed-browser",
            command="/usr/local/bin/python3",
            arguments=["-I", _SHARED if shared else _CLIENT, "start" if handoff else "status"],
            timeout=BROWSER_START.execution if handoff else BROWSER_STATUS.execution,
            stdin_data=handoff.model_dump_json(exclude_none=True).encode() + b"\n" if handoff else None,
            touch_idle=handoff is not None,
        )
        if code:
            raise UpstreamError("浏览器客户端未确认操作结果", code="sandbox_service_unavailable")
    except UpstreamError:
        if shared or handoff or body.owner:
            raise
        # 旧模板可能连专用账号都没有，来宾程序启动前就会失败。
        missing, _ = provider.run_guest_program(
            body.uid, generation, user="user", command="/usr/bin/test", arguments=["-x", _CLIENT], timeout=5
        )
        if missing == 1:
            raise StateConflictError("运行环境需要升级浏览器客户端", code="sandbox_service_unsupported")
        raise
    return verified_status(output).model_dump(exclude_unset=True)
