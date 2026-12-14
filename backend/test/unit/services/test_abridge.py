"""验证 aBridge 凭据用途、地址修订与初始化产物。"""

import hashlib
import importlib.util
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization

from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.mcp.runtime import MCPUnavailableError
from yuxi.modules.extensions.mcp.service import runtime_mcp_failure
from yuxi.modules.extensions.plugins.abridge import browser_enrollment, client, managed_browser
from yuxi.modules.extensions.plugins.abridge.browser_guest import BrowserGuestStatus
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection, abridge_options
from yuxi.modules.sandbox.repositories.environments import RegisteredSandbox
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, StateConflictError, UpstreamError


@asynccontextmanager
async def _database():
    """唤醒与签发用例替换真实会话，业务查询由各自 mock 承接。"""
    yield None


def test_options_expose_service_address_and_default_off_opt_in(monkeypatch):
    """地址覆盖保持原有语义，托管浏览器开关默认关闭，旧凭据不再暴露。"""
    monkeypatch.setenv("ABRIDGE_URL", "http://abridge:8765")
    monkeypatch.setenv("ABRIDGE_ADMIN_TOKEN", "environment-admin")
    assert abridge_options.resolve({"admin_token": "retired-secret"}) == {
        "url": "http://abridge:8765",
        "allow_shadow_managed_browser": False,
    }
    assert abridge_options.resolve({"url": "https://bridge.example", "allow_shadow_managed_browser": True}) == {
        "url": "https://bridge.example",
        "allow_shadow_managed_browser": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin",
    [
        "not-a-url",
        "ftp://bridge.example",
        "https://user:secret@bridge.example",
        "https://bridge.example/path",
        "https://bridge.example?q=1",
        "https://bridge.example#fragment",
    ],
)
async def test_invalid_origin_is_rejected_before_outbound(monkeypatch, origin):
    """环境地址与数据库旧值均不能绕过实际出站边界。"""
    from yuxi.modules.extensions.plugins.abridge.options import connection_settings

    async def stored(self, db=None):
        """模拟数据库已保存的地址。"""
        return {"url": origin}

    monkeypatch.setattr(type(abridge_options), "get", stored)
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example")
    with pytest.raises(StateConflictError, match="地址配置无效"):
        await connection_settings(db=object())


@pytest.mark.asyncio
async def test_connection_normalizes_root_slashes_and_checks_public_origin(monkeypatch):
    """合法根地址不会产生双斜杠，公开地址同样必须是 origin。"""
    from yuxi.modules.extensions.plugins.abridge.options import connection_settings

    async def stored(self, db=None):
        """提供含尾斜杠的服务根地址。"""
        return {"url": "http://abridge:8765/", "allow_shadow_managed_browser": False}

    monkeypatch.setattr(type(abridge_options), "get", stored)
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example/")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ENABLED", "true")
    settings = await connection_settings(db=object())
    assert settings.configured
    assert settings.service_origin + "/mcp" == "http://abridge:8765/mcp"
    assert settings.public_origin == "https://bridge.example"
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example/path")
    with pytest.raises(StateConflictError, match="地址配置无效"):
        await connection_settings(db=object())


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_auth_does_not_send_delegation_to_other_endpoint_or_changed_configuration(monkeypatch, changed):
    """旧对象和非 MCP 请求均在签发前明确拒绝。"""
    captured = AbridgeConnection("https://bridge.example", "https://bridge.example", True)

    async def settings():
        """模拟下一次出站时已提交的地址配置。"""
        return AbridgeConnection("https://replacement.example", captured.public_origin, True) if changed else captured

    monkeypatch.setattr(client, "connection_settings", settings)
    auth = client.AbridgeAuth("actor", captured)
    request = httpx.Request("POST", captured.service_origin + ("/mcp" if changed else "/api/admin/users"))
    with pytest.raises(StateConflictError):
        await anext(auth.async_auth_flow(request))
    assert "Authorization" not in request.headers
    assert "admin-private" not in repr(auth.__dict__)


def test_init_writes_persistent_independent_key_and_preserves_secrets(tmp_path):
    """重复配置保留实际密钥字节与凭据，不触碰其他环境项。"""
    script = Path(__file__).resolve().parents[4] / "scripts/init_abridge.py"
    if not script.is_file():
        pytest.skip("API 镜像未挂载仓库脚本，宿主配置测试负责该契约")
    spec = importlib.util.spec_from_file_location("init_abridge", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env_file = tmp_path / "settings.env"
    key_file = tmp_path / "identity/provider.pem"
    env_file.write_text(
        f"UNRELATED=keep\nYUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE={key_file}\n"
        "ABRIDGE_ADMIN_TOKEN=fixture#hash\nYUXI_OIDC_PROVIDER_CLIENT_SECRET=fixture with spaces\n"
    )
    module.initialize(env_file, "http://localhost:35173", "http://localhost:18765")
    first_env, first_key = env_file.read_bytes(), key_file.read_bytes()
    module.initialize(env_file, "http://localhost:35173", "http://localhost:18765")
    assert env_file.read_bytes() == first_env
    assert key_file.read_bytes() == first_key
    assert serialization.load_pem_private_key(first_key, password=None).key_size >= 2048
    assert key_file.stat().st_mode & 0o777 == 0o640
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert b"UNRELATED=keep" in first_env
    from dotenv import dotenv_values

    values = dotenv_values(env_file, interpolate=False)
    assert values["ABRIDGE_ADMIN_TOKEN"] == "fixture#hash"
    assert values["YUXI_OIDC_PROVIDER_CLIENT_SECRET"] == "fixture with spaces"


@pytest.mark.parametrize("last_seen", [None, 1730000000, 1730000000.125])
def test_device_last_seen_preserves_numeric_timestamp(last_seen):
    """设备心跳时间支持整数和小数秒，不截断远端精度。"""
    from yuxi.modules.extensions.plugins.abridge.service import DeviceList

    device = {"id": "one", "name": "电脑", "kind": "computer", "status": "online", "last_seen": last_seen}
    result = DeviceList.model_validate({"devices": [device]}).model_dump()
    assert result["devices"][0]["last_seen"] == last_seen


@pytest.mark.parametrize("platform", [None, "macOS", "Windows 11", "Android 15", "Browser", "Linux"])
def test_device_platform_is_preserved_for_display(platform):
    """平台来自远端设备，不因展示投影丢失或限制未知系统。"""
    from yuxi.modules.extensions.plugins.abridge.service import DeviceList

    device = {"id": "one", "name": "电脑", "kind": "computer", "status": "online", "platform": platform}
    result = DeviceList.model_validate({"devices": [device]}).model_dump()
    assert result["devices"][0]["platform"] == platform


@pytest.mark.parametrize("field,value", [("paused", "false"), ("name", None), ("id", 123), ("last_seen", "1730000000.125")])
def test_device_wire_values_are_not_coerced(field, value):
    """远端类型错误不得被转换成貌似有效的设备状态。"""
    from pydantic import ValidationError

    from yuxi.modules.extensions.plugins.abridge.service import DeviceList

    device = {"id": "one", "name": "电脑", "kind": "computer", "status": "offline", "paused": False}
    with pytest.raises(ValidationError):
        DeviceList.model_validate({"devices": [device | {field: value}]})


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "key_issued"), [("yes", True), (True, "on")])
async def test_read_binding_rejects_malformed_protocol_flags(monkeypatch, enabled, key_issued):
    """上游协议中的非布尔值不能确认部署可用或凭据已兑换。"""
    origin = "https://bridge.example"
    binding = {"installation_id": "vm", "revision": 1, "device_id": "browser", "status": "online", "key_issued": key_issued}
    reply = {"version": 2, "enabled": enabled, "browser_origin": origin, "binding": binding}
    monkeypatch.setattr(browser_enrollment, "_request", AsyncMock(return_value=reply))
    with pytest.raises(UpstreamError) as rejected:
        await browser_enrollment.read_binding(ActorScope(uid="user", app_id=None), AbridgeConnection(origin, origin, True))
    assert rejected.value.code == "abridge_managed_browser_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("public_origin,enabled", [("", True), ("https://bridge.example", False)])
async def test_incomplete_configuration_blocks_direct_connection_and_existing_auth(monkeypatch, public_origin, enabled):
    """公开来源缺失或关闭签发时，直接连接与已有认证对象都不能继续出站。"""
    captured = AbridgeConnection("http://abridge:8765", "https://bridge.example", True)

    async def settings():
        """返回出站时的部署状态。"""
        return AbridgeConnection(captured.service_origin, public_origin, enabled)

    monkeypatch.setattr(client, "connection_settings", settings)
    with pytest.raises(StateConflictError, match="未配置"):
        await client.abridge_mcp_connection(uid="actor")
    request = httpx.Request("POST", captured.service_origin + "/mcp")
    with pytest.raises(StateConflictError, match="未配置"):
        await anext(client.AbridgeAuth("actor", captured).async_auth_flow(request))
    assert "Authorization" not in request.headers


def test_managed_browser_http_requires_deployment_opt_in(monkeypatch):
    """只对部署明确配置的公开来源开启 HTTP。"""
    from yuxi.modules.extensions.plugins.abridge.managed_browser import _managed_origin_allowed

    http_origin = AbridgeConnection("http://abridge:8765", "http://bridge.example", True)
    https_origin = AbridgeConnection("http://abridge:8765", "https://bridge.example", True)
    monkeypatch.delenv("ABRIDGE_ALLOW_INSECURE_HTTP", raising=False)
    assert _managed_origin_allowed(https_origin)
    assert not _managed_origin_allowed(http_origin)
    monkeypatch.setenv("ABRIDGE_ALLOW_INSECURE_HTTP", "true")
    assert _managed_origin_allowed(http_origin)


@pytest.mark.asyncio
@pytest.mark.parametrize(("exit_code", "payload"), [(1, b'{"status":"running"}'), (0, b"invalid"), (0, b'{"status":"running"}')])
async def test_browser_client_requires_a_successful_exit_and_complete_status(exit_code, payload):
    """进程失败、回执损坏和缺少绑定均不能报告已连接。"""

    def run_guest_program(uid, generation, *, command, **options):
        return (0, b"") if command == "/usr/bin/test" else (exit_code, payload)

    with pytest.raises(UpstreamError) as failure:
        await managed_browser.browser_status(SimpleNamespace(run_guest_program=run_guest_program), "owner", 1)
    assert failure.value.code == "sandbox_service_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "remote", "expected"),
    [
        ("running", "online", "ready"),
        ("running", "offline", "offline"),
        ("paused", "online", "offline"),
        ("failed", "online", "not_connected"),
    ],
)
async def test_personal_browser_status_reads_registered_device_without_guest_commands(monkeypatch, state, remote, expected):
    """普通刷新回读登记和在线状态，已休眠的 VM 即使还留有上游心跳也显示离线。"""
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True)
    binding = managed_browser.BrowserBinding(
        installation_id=hashlib.sha256(b"existing-vm").hexdigest(),
        revision=1,
        device_id="browser",
        status=remote,
        key_issued=True,
    )

    @asynccontextmanager
    async def database():
        """不使用真实连接，仅替换此测试的外部状态读取。"""
        yield None

    guest = AsyncMock(side_effect=AssertionError("查看状态不调用来宾"))
    monkeypatch.setattr(managed_browser.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(managed_browser, "_require_actor", AsyncMock())
    monkeypatch.setattr(managed_browser, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(managed_browser, "registered_sandbox", AsyncMock(return_value=RegisteredSandbox(1, "existing-vm", state)))
    monkeypatch.setattr(managed_browser, "get_sandbox_provider", lambda: SimpleNamespace(backend="cube"))
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(managed_browser, "browser_status", guest)

    assert (await managed_browser.personal_browser_status("owner")).status == expected
    guest.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_run_does_not_enter_managed_delegation(monkeypatch):
    """APP 开关关闭后，已有 Run 和 Worker 的个人会话仍直接签普通委托。"""
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True, allow_shadow_managed_browser=True)
    context = BaseContext(
        uid="owner",
        actor_scope=ActorScope(uid="owner", app_id=None),
        run_id="run",
        worker_id="worker",
    )
    monkeypatch.setattr(managed_browser, "managed_run_delegation", AsyncMock(side_effect=AssertionError("个人运行不检查 Run 或 VM")))
    monkeypatch.setattr(
        client,
        "connection_settings",
        AsyncMock(side_effect=[settings, replace(settings, allow_shadow_managed_browser=False)]),
    )
    issue = AsyncMock(return_value="fixture-platform-token")
    monkeypatch.setattr(client, "issue_abridge_delegation", issue)

    config = await client.abridge_mcp_connection(uid=context.uid, context=context)
    request = httpx.Request("POST", config["url"])
    authenticated = await anext(config["auth"].async_auth_flow(request))

    assert authenticated.headers["Authorization"] == "Bearer fixture-platform-token"
    issue.assert_awaited_once_with("owner", settings.public_origin + "/mcp")


@pytest.mark.parametrize(
    ("scope_uid", "run_id", "worker_id"),
    [("other", "run", "worker"), ("actor", None, "worker"), ("actor", "run", None)],
)
@pytest.mark.asyncio
async def test_abridge_rejects_incomplete_app_run_identity(monkeypatch, scope_uid, run_id, worker_id):
    """APP 身份缺少执行绑定时，任何签发路径都不可用。"""
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True)
    context = BaseContext(uid="actor", actor_scope=ActorScope(scope_uid, "app", 1), run_id=run_id, worker_id=worker_id)
    monkeypatch.setattr(client, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(client, "issue_abridge_delegation", AsyncMock(return_value="unexpected-personal-token"))
    monkeypatch.setattr(managed_browser, "managed_run_delegation", AsyncMock(return_value="unexpected-app-token"))

    config = await client.abridge_mcp_connection(uid=context.uid, context=context)
    request = httpx.Request("POST", config["url"])
    with pytest.raises(PermissionDeniedError, match="执行身份"):
        await anext(config["auth"].async_auth_flow(request))
    assert "Authorization" not in request.headers


@pytest.mark.parametrize(
    ("failure", "unavailable"),
    [
        (PermissionDeniedError("授权已撤销", code="abridge_managed_browser_revoked"), ("授权已撤销", True)),
        (StateConflictError("设备已离线", code="abridge_managed_browser_offline"), ("设备已离线", False)),
        (PermissionDeniedError("执行租约已失效"), None),
    ],
)
@pytest.mark.asyncio
async def test_abridge_app_delegation_distinguishes_connector_and_execution_failures(monkeypatch, failure, unavailable):
    """设备拒绝和离线保留局部失败语义，执行撤权穿透 MCP 的异常包装。"""
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True)
    context = BaseContext(uid="actor", actor_scope=ActorScope("actor", "app", 1), run_id="run", worker_id="worker")
    monkeypatch.setattr(client, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(client, "issue_abridge_delegation", AsyncMock(return_value="unexpected-personal-token"))
    monkeypatch.setattr(managed_browser, "managed_run_delegation", AsyncMock(side_effect=failure))

    config = await client.abridge_mcp_connection(uid=context.uid, context=context)
    request = httpx.Request("POST", config["url"])
    with pytest.raises((MCPUnavailableError, PermissionDeniedError)) as rejected:
        await anext(config["auth"].async_auth_flow(request))
    wrapped = ExceptionGroup("MCP HTTP task", [rejected.value])
    if unavailable is None:
        with pytest.raises(PermissionDeniedError, match="租约已失效"):
            runtime_mcp_failure(wrapped)
    else:
        assert runtime_mcp_failure(wrapped) == unavailable
    assert "Authorization" not in request.headers


@pytest.mark.parametrize(
    ("sandbox_state", "remote_state", "expected"),
    [
        ("running", "offline", "issued"),
        ("paused", "online", "issued"),
        ("running", "online", "issued"),
        ("failed", "online", "denied"),
        ("paused", "online", "missing"),
        ("running", "revoked", "revoked"),
        ("running", "paused", "paused"),
    ],
)
@pytest.mark.asyncio
async def test_app_delegation_signs_without_touching_the_sandbox(monkeypatch, sandbox_state, remote_state, expected):
    """发现和普通调用只签发当前授权委托；休眠设备仍可列到，恢复只属于 session_open 钩子。"""
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True, allow_shadow_managed_browser=True)
    scope = ActorScope(uid="owner", app_id="app", api_key_id=1)
    instance = (3, "existing-vm")
    binding = None
    if expected != "missing":
        binding = managed_browser.BrowserBinding(
            installation_id=hashlib.sha256(b"existing-vm").hexdigest(),
            revision=2,
            device_id="device",
            status=remote_state,
            key_issued=True,
        )
    run = SimpleNamespace(
        app_id="app",
        api_key_id=1,
        status="running",
        worker_id="worker",
        lease_expires_at=utc_now() + timedelta(minutes=1),
    )
    guest = AsyncMock(side_effect=AssertionError("签发委托不触达来宾"))
    no_resume = Mock(side_effect=AssertionError("签发委托不唤醒 VM"))
    provider = SimpleNamespace(backend="cube", prepare_instance=no_resume, run_guest_program=guest)
    monkeypatch.setattr(managed_browser.pg_manager, "get_async_session_context", _database)
    monkeypatch.setattr(managed_browser.AgentRunRepository, "get_run_for_user", AsyncMock(return_value=run))
    monkeypatch.setattr(managed_browser, "_require_actor", AsyncMock())
    monkeypatch.setattr(managed_browser, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(managed_browser, "registered_sandbox", AsyncMock(return_value=RegisteredSandbox(*instance, sandbox_state)))
    monkeypatch.setattr(managed_browser, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(managed_browser, "sign_browser_request", lambda *args, **claims: claims)

    if expected == "denied":
        with pytest.raises(PermissionDeniedError, match="运行环境异常") as denied:
            await managed_browser.managed_run_delegation(scope, "run", "worker", settings)
        assert denied.value.code == "sandbox_unavailable"
    elif expected == "missing":
        with pytest.raises(StateConflictError, match="请先登记") as missing:
            await managed_browser.managed_run_delegation(scope, "run", "worker", settings)
        assert missing.value.code == "abridge_managed_browser_binding_missing"
    elif expected == "revoked":
        with pytest.raises(PermissionDeniedError, match="授权已撤销") as revoked:
            await managed_browser.managed_run_delegation(scope, "run", "worker", settings)
        assert revoked.value.code == "abridge_managed_browser_revoked"
    elif expected == "paused":
        with pytest.raises(StateConflictError, match="已暂停") as paused:
            await managed_browser.managed_run_delegation(scope, "run", "worker", settings)
        assert paused.value.code == "abridge_managed_browser_paused"
    else:
        assert await managed_browser.managed_run_delegation(scope, "run", "worker", settings) == {
            "installation_id": binding.installation_id,
            "revision": 2,
        }
    guest.assert_not_awaited()
    no_resume.assert_not_called()


_WAKE_CONNECTION = AbridgeConnection("http://abridge:8765", "https://bridge.example", True, allow_shadow_managed_browser=True)


def _wake_fixtures(monkeypatch, *, sandbox_state, remote_state, guest_state="ok", registered=True, installation="existing-vm"):
    """装配 session_open 唤醒用例的登记、VM 与来宾状态，返回动作记录。"""
    settings = _WAKE_CONNECTION
    instance = (3, installation)
    binding = managed_browser.BrowserBinding(
        installation_id=hashlib.sha256(b"existing-vm").hexdigest(),
        revision=2,
        device_id="device",
        status=remote_state,
        key_issued=True,
    )
    actions = []
    # 来宾进程状态与 VM 生命周期分开演化：休眠 VM 上不会有来宾回执，唤醒后进程即运行。
    vm_up = sandbox_state == "running"

    def prepare(uid, *, expected):
        nonlocal vm_up
        assert uid == "owner" and expected == (instance[0], installation)
        actions.append("resume")
        vm_up = True
        return expected

    def run_guest_program(uid, generation, *, user, command, arguments, timeout, stdin_data=None, touch_idle=False):
        nonlocal vm_up
        assert uid == "owner" and generation == instance[0]
        action, handoff = arguments[-1], stdin_data
        actions.append(action)
        if action == "status" and guest_state == "lost":
            return 0, b'{"status":"unbound"}'
        if action == "start":
            assert json.loads(handoff) == {"revision": 2, "device_id": "device", "browser_origin": settings.public_origin}
            binding.status = "online"
            vm_up = True
        connected = vm_up and binding.status == "online"
        return 0, json.dumps(
            {
                "status": "running" if connected or guest_state == "disconnected" else "bound",
                "revision": 2,
                "device_id": "device",
                "browser_origin": settings.public_origin,
                "connected": connected,
            }
        ).encode()

    provider = SimpleNamespace(backend="cube", prepare_instance=prepare, run_guest_program=run_guest_program)
    monkeypatch.setattr(managed_browser, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(managed_browser, "_require_actor", AsyncMock())
    monkeypatch.setattr(managed_browser, "_wake_app_lease", AsyncMock())
    monkeypatch.setattr(managed_browser, "_installation_access", AsyncMock())
    monkeypatch.setattr(managed_browser.pg_manager, "get_async_session_context", _database)
    sandbox_row = None if sandbox_state is None else RegisteredSandbox(*instance, sandbox_state)
    monkeypatch.setattr(managed_browser, "registered_sandbox", AsyncMock(return_value=sandbox_row))
    target = binding if registered else None
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=target))

    @asynccontextmanager
    async def lock(uid):
        """模拟独立唤醒锁的获取与释放。"""
        actions.append("lock")
        yield True

    monkeypatch.setattr(managed_browser, "_wake_lock", lock)
    return actions, binding


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sandbox_state", "remote_state", "guest_state", "actions", "expected"),
    [
        ("paused", "offline", "ok", ["lock", "resume", "status", "start", "status"], True),
        ("running", "online", "ok", ["lock", "status"], True),
        ("running", "offline", "disconnected", ["lock", "resume", "status", "start", "status"], True),
    ],
)
async def test_session_open_wakes_only_the_registered_browser(monkeypatch, sandbox_state, remote_state, guest_state, actions, expected):
    """休眠与仅来宾离线的设备走唤醒并复用绑定；两端均已就绪的设备在锁内复核后不再触达 VM。"""
    recorded, _ = _wake_fixtures(monkeypatch, sandbox_state=sandbox_state, remote_state=remote_state, guest_state=guest_state)
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id="app", api_key_id=1), run_id="run", worker_id="worker")

    assert await managed_browser.wake_registered_browser(context, "device", settings=_WAKE_CONNECTION) is expected
    assert recorded == actions


@pytest.mark.parametrize(
    ("device", "sandbox_state", "outcome"),
    [("other-device", "paused", "passthrough"), ("device", None, "no-vm")],
)
@pytest.mark.asyncio
async def test_session_open_passes_through_without_waking(monkeypatch, device, sandbox_state, outcome):
    """普通设备直通由 aBridge 拒绝会话；登记缺失只在锁内只读拒绝，均不触达 VM 与来宾。"""
    actions, _ = _wake_fixtures(monkeypatch, sandbox_state=sandbox_state, remote_state="offline")
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id="app", api_key_id=1), run_id="run", worker_id="worker")

    if outcome == "passthrough":
        assert not await managed_browser.wake_registered_browser(context, device, settings=_WAKE_CONNECTION)
        assert actions == []
    else:
        with pytest.raises(StateConflictError, match="请先登记") as refused:
            await managed_browser.wake_registered_browser(context, device, settings=_WAKE_CONNECTION)
        assert refused.value.code == "abridge_managed_browser_binding_missing"
        assert actions == ["lock"]


@pytest.mark.asyncio
async def test_session_open_rejects_rebuilt_generation_and_wake_failure(monkeypatch):
    """VM 换代后必须先重连；来宾绑定丢失时唤醒失败但事务锁已随 session 释放，可安全重试。"""
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id=None), run_id="run", worker_id="worker")
    actions, _ = _wake_fixtures(monkeypatch, sandbox_state="paused", remote_state="offline", guest_state="ok", installation="replaced-vm")
    with pytest.raises(StateConflictError, match="重新连接") as stale:
        await managed_browser.wake_registered_browser(context, "device", settings=_WAKE_CONNECTION)
    assert stale.value.code == "abridge_managed_browser_binding_missing"
    assert actions == ["lock"]

    actions, _ = _wake_fixtures(monkeypatch, sandbox_state="paused", remote_state="offline", guest_state="lost")
    with pytest.raises(PermissionDeniedError, match="绑定已丢失") as missing:
        await managed_browser.wake_registered_browser(context, "device", settings=_WAKE_CONNECTION)
    assert missing.value.code == "abridge_managed_browser_binding_missing"
    assert actions == ["lock", "resume", "status"]


@pytest.mark.asyncio
async def test_wake_timeout_fails_loudly_and_restarts_only_once(monkeypatch):
    """已运行但远端仍未上线时等待就绪；超时明确失败，不在失败前触发第二次启动。"""
    actions, _ = _wake_fixtures(monkeypatch, sandbox_state="paused", remote_state="offline", guest_state="ok")
    monkeypatch.setattr(managed_browser, "_wait_browser_online", AsyncMock(return_value=False))
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id=None), run_id="run", worker_id="worker")

    with pytest.raises(StateConflictError, match="仍未上线") as timeout:
        await managed_browser.wake_registered_browser(context, "device", settings=_WAKE_CONNECTION)
    assert timeout.value.code == "abridge_managed_browser_offline"
    assert actions.count("start") == 1


@pytest.mark.asyncio
async def test_concurrent_session_open_retries_on_busy_wake_lock(monkeypatch):
    """另一唤醒持有事务锁时抛可重试冲突，且发生在任何身份、锁动作、VM 与来宾触达之前。"""
    actions, _ = _wake_fixtures(monkeypatch, sandbox_state="paused", remote_state="offline", guest_state="ok")

    @asynccontextmanager
    async def busy(uid):
        """模拟锁被另一唤醒占用的临界区。"""
        actions.append("busy")
        yield False

    monkeypatch.setattr(managed_browser, "_wake_lock", busy)
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id="app", api_key_id=1), run_id="run", worker_id="worker")

    with pytest.raises(StateConflictError, match="稍后重试") as busy_lock:
        await managed_browser.wake_registered_browser(context, "device", settings=_WAKE_CONNECTION)
    assert busy_lock.value.code == "abridge_browser_wake_busy"
    assert actions == ["busy"]


@pytest.mark.asyncio
async def test_app_identity_loss_blocks_wake_before_any_vm_touch(monkeypatch):
    """Run 租约或 APP 授权失效时，唤醒在触达锁和来宾之前被拒绝。"""
    _wake_fixtures(monkeypatch, sandbox_state="paused", remote_state="offline", guest_state="ok")
    denied = PermissionDeniedError("托管浏览器需要当前执行身份和有效运行租约")
    monkeypatch.setattr(managed_browser, "_wake_app_lease", AsyncMock(side_effect=denied))
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id="app", api_key_id=1), run_id="run", worker_id="worker")

    with pytest.raises(PermissionDeniedError, match="运行租约"):
        await managed_browser.wake_registered_browser(context, "device", settings=_WAKE_CONNECTION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "name", "arguments", "wakes"),
    [
        ("tools/call", "session_open", {"device_id": "b1", "capabilities": ["browser"]}, True),
        ("tools/call", "session_open", {"device_id": "b1", "capabilities": ["screen"]}, False),
        ("tools/call", "session_open", {"device_id": "b1", "capabilities": ["browser", "screen"]}, False),
        ("tools/call", "session_open", {"device_id": "b1"}, False),
        ("tools/call", "devices_list", {}, False),
        ("tools/list", "session_open", {"device_id": "b1", "capabilities": ["browser"]}, False),
    ],
)
async def test_session_open_wake_is_limited_to_authorized_browser_tool(monkeypatch, method, name, arguments, wakes):
    """只有实际的 aBridge 浏览器工具请求触发唤醒，未匹配登记时仍发送原请求。"""
    wake = AsyncMock(return_value=False)
    monkeypatch.setattr(managed_browser, "wake_registered_browser", wake)
    monkeypatch.setattr(client, "connection_settings", AsyncMock(return_value=_WAKE_CONNECTION))
    monkeypatch.setattr(client.AbridgeAuth, "_issue_token", AsyncMock(return_value="delegation"))
    context = BaseContext(actor_scope=ActorScope(uid="owner", app_id=None))
    auth = client.AbridgeAuth("owner", _WAKE_CONNECTION, AsyncMock(), context=context)
    request = httpx.Request(
        "POST",
        _WAKE_CONNECTION.service_origin + "/mcp",
        json={
            "method": method,
            "params": {"name": name, "arguments": arguments},
        },
    )

    assert await anext(auth.async_auth_flow(request)) is request
    if wakes:
        wake.assert_awaited_once_with(context, "b1", settings=_WAKE_CONNECTION)
    else:
        wake.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_open_rejects_revoked_connector_before_browser_wake(monkeypatch):
    """出站检查撤销的浏览器会话请求不能唤醒来宾或签发凭据。"""
    wake = AsyncMock()
    sign = AsyncMock()
    monkeypatch.setattr(managed_browser, "wake_registered_browser", wake)
    monkeypatch.setattr(client, "connection_settings", AsyncMock(return_value=_WAKE_CONNECTION))
    monkeypatch.setattr(client.AbridgeAuth, "_issue_token", sign)
    context = BaseContext(actor_scope=ActorScope(uid="owner", app_id=None))
    policy = AsyncMock(side_effect=StateConflictError("MCP 工具已停用"))
    auth = client.AbridgeAuth("owner", _WAKE_CONNECTION, policy, context=context)
    request = httpx.Request(
        "POST",
        _WAKE_CONNECTION.service_origin + "/mcp",
        json={
            "method": "tools/call",
            "params": {"name": "session_open", "arguments": {"device_id": "b1", "capabilities": ["browser"]}},
        },
    )

    with pytest.raises(StateConflictError, match="工具已停用"):
        await anext(auth.async_auth_flow(request))
    policy.assert_awaited_once_with(request)
    wake.assert_not_awaited()
    sign.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_open_reports_wake_conflict_without_sending_tool_call(monkeypatch):
    """锁竞争保留可重试的具体原因，失败的打开请求留在本地。"""
    wake = AsyncMock(side_effect=StateConflictError("另一唤醒正在进行", code="abridge_browser_wake_busy"))
    sign = AsyncMock()
    monkeypatch.setattr(managed_browser, "wake_registered_browser", wake)
    monkeypatch.setattr(client, "connection_settings", AsyncMock(return_value=_WAKE_CONNECTION))
    monkeypatch.setattr(client.AbridgeAuth, "_issue_token", sign)
    context = BaseContext(actor_scope=ActorScope(uid="owner", app_id=None))
    auth = client.AbridgeAuth("owner", _WAKE_CONNECTION, AsyncMock(), context=context)
    request = httpx.Request(
        "POST",
        _WAKE_CONNECTION.service_origin + "/mcp",
        json={
            "method": "tools/call",
            "params": {"name": "session_open", "arguments": {"device_id": "b1", "capabilities": ["browser"]}},
        },
    )

    with pytest.raises(MCPUnavailableError, match="另一唤醒正在进行") as failure:
        await anext(auth.async_auth_flow(request))
    assert runtime_mcp_failure(failure.value) == ("另一唤醒正在进行", False)
    sign.assert_not_awaited()


@pytest.mark.asyncio
async def test_paused_guest_does_not_reactivate_even_if_server_is_online(monkeypatch):
    """暂停尚未同步到远端时，在线与占用都不能恢复控制。"""
    actions, binding = _wake_fixtures(monkeypatch, sandbox_state="running", remote_state="online")
    guest = BrowserGuestStatus(
        status="running",
        connected=True,
        active=True,
        paused=True,
        device_id=binding.device_id,
        revision=binding.revision,
        browser_origin=_WAKE_CONNECTION.public_origin,
    )
    monkeypatch.setattr(managed_browser, "browser_status", AsyncMock(return_value=guest))
    context = SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id=None))
    assert not guest.ready(binding, _WAKE_CONNECTION)
    with pytest.raises(StateConflictError, match="已暂停"):
        await managed_browser.wake_registered_browser(context, binding.device_id, settings=_WAKE_CONNECTION)
    assert actions == ["lock"]


@pytest.mark.asyncio
async def test_wake_rechecks_revision_before_resuming_vm(monkeypatch):
    """等待锁期间同一设备换绑，不能用新版本继续旧请求。"""
    actions, binding = _wake_fixtures(monkeypatch, sandbox_state="paused", remote_state="offline")
    changed = binding.model_copy(update={"revision": binding.revision + 1})
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(side_effect=[binding, changed]))
    with pytest.raises(StateConflictError, match="重新连接"):
        await managed_browser.wake_registered_browser(
            SimpleNamespace(actor_scope=ActorScope(uid="owner", app_id=None)), binding.device_id, settings=_WAKE_CONNECTION
        )
    assert actions == ["lock"]


@pytest.mark.asyncio
async def test_wait_rejects_moved_installation_even_with_same_device_revision(monkeypatch):
    """等待上线时登记迁到另一实例，不能把它的心跳当作原实例就绪。"""
    actions, binding = _wake_fixtures(monkeypatch, sandbox_state="running", remote_state="online")
    changed = binding.model_copy(update={"installation_id": "another-vm"})
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=changed))
    with pytest.raises(StateConflictError, match="登记已改变"):
        await managed_browser._wait_browser_online(
            managed_browser.get_sandbox_provider(), ActorScope(uid="owner", app_id=None), (3, "existing-vm"), _WAKE_CONNECTION, binding
        )
    assert not actions


@pytest.mark.asyncio
async def test_personal_reconnect_does_not_replace_issued_registration_on_guest_mismatch(monkeypatch):
    """同一实例上旧 Profile 的版本落后时，重连不得静默签发替代凭据。"""
    _, binding = _wake_fixtures(monkeypatch, sandbox_state="running", remote_state="online")
    provider = managed_browser.get_sandbox_provider()
    provider.prepare_instance = Mock(return_value=(3, "existing-vm"))
    guest = BrowserGuestStatus(
        status="bound", device_id=binding.device_id, revision=binding.revision - 1, browser_origin=_WAKE_CONNECTION.public_origin
    )
    monkeypatch.setattr(managed_browser, "_installation_access", AsyncMock(return_value=(_WAKE_CONNECTION, "owner")))
    monkeypatch.setattr(managed_browser, "require_browser_client", AsyncMock())
    monkeypatch.setattr(managed_browser, "browser_status", AsyncMock(return_value=guest))
    register = AsyncMock()
    monkeypatch.setattr(managed_browser, "register_browser", register)
    with pytest.raises(StateConflictError) as refused:
        await managed_browser.provision_personal_browser("owner")
    assert refused.value.code == "abridge_managed_browser_binding_changed"
    register.assert_not_awaited()
