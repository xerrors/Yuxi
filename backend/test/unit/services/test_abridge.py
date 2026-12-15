"""验证 aBridge 凭据用途、地址修订与初始化产物。"""

import asyncio
import hashlib
import importlib.util
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization

from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.mcp.runtime import MCPUnavailableError
from yuxi.modules.extensions.mcp.service import runtime_mcp_failure
from yuxi.modules.extensions.plugins.abridge import activity, browser_enrollment, client, managed_browser
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection, abridge_options
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest, RunOwner
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, StateConflictError, UpstreamError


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
        f"UNRELATED=keep\nABRIDGE_MANAGED_BROWSER_ENABLED=true\nYUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE={key_file}\n"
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
    assert b"ABRIDGE_BROWSER_HOST_TOKEN=" in first_env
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


@pytest.mark.parametrize("origin", ["https://user@bridge.example", "https://bridge.example/admin", "https://bridge.example?mode=test"])
def test_pause_check_rejects_invalid_service_origin(monkeypatch, origin):
    """Runner 不向带账号、路径或查询的地址发送专用凭据。"""
    monkeypatch.setenv("ABRIDGE_URL", origin)
    monkeypatch.setenv("ABRIDGE_BROWSER_HOST_TOKEN", "x" * 32)
    with pytest.raises(RuntimeError, match="服务地址"):
        activity.browser_pause_checks()


def test_browser_pause_check_requires_explicit_idle(monkeypatch):
    """仅明确的空闲答复允许休眠，关闭登记后仍须保护已有会话。"""
    monkeypatch.setenv("ABRIDGE_MANAGED_BROWSER_ENABLED", "false")
    monkeypatch.delenv("ABRIDGE_BROWSER_HOST_TOKEN", raising=False)
    assert activity.browser_pause_checks() == ()
    monkeypatch.setenv("ABRIDGE_URL", "http://abridge:8765")
    monkeypatch.setenv("ABRIDGE_BROWSER_HOST_TOKEN", "x" * 32)
    (check,) = activity.browser_pause_checks()
    answers = iter([{"busy": True}, {"busy": False}, {"busy": 0}, {}])

    def post(url, **options):
        assert url == "http://abridge:8765/api/browser-host/activity"
        assert options["json"] == {"installation_id": hashlib.sha256(b"instance").hexdigest()}
        assert options["headers"] == {"Authorization": "Bearer " + "x" * 32}
        assert not options["trust_env"] and not options["follow_redirects"]
        return httpx.Response(200, json=next(answers), request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    installation = hashlib.sha256(b"instance").hexdigest()
    assert not check(installation)
    assert check(installation)
    for _ in range(2):
        with pytest.raises(ValueError):
            check(installation)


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
@pytest.mark.parametrize("payload", [{"error": "invalid"}, {"status": "running"}])
async def test_browser_client_requires_a_complete_status(payload):
    """回执损坏和缺少绑定均不能报告已连接。"""
    browser = SimpleNamespace(browser_status=AsyncMock(return_value=payload))
    with pytest.raises(UpstreamError) as failure:
        await managed_browser.browser_status(browser, BrowserRequest(uid="owner", identity=_instance("running").identity, owner=None))
    assert failure.value.code == "sandbox_service_unavailable"


def _instance(state):
    """模拟仅有安装摘要的 Runner 公开身份。"""
    return BrowserInstance(identity="1" * 64, installation_id=hashlib.sha256(b"existing-vm").hexdigest(), state=state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "remote", "expected"),
    [
        ("running", "online", "ready"),
        ("running", "offline", "offline"),
        ("paused", "online", "offline"),
        ("failed", "online", "not_connected"),
        (None, "online", "not_connected"),
        ("unsupported", "online", "unavailable"),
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
    client = SimpleNamespace(inspect_browser=AsyncMock(return_value=_instance(state) if state else None))
    if state == "unsupported":
        client.inspect_browser.side_effect = StateConflictError("不支持", code="abridge_managed_browser_requires_cube")
    monkeypatch.setattr(managed_browser, "SandboxClient", lambda: client)
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(managed_browser, "browser_status", guest)

    assert (await managed_browser.personal_browser_status("owner")).status == expected
    client.inspect_browser.assert_awaited_once_with("owner")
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
    assert issue.await_args.args == ("owner", settings.public_origin + "/mcp")
    assert json.loads(issue.await_args.kwargs["host_context"]) == {
        "run_id": "run",
        "worker_id": "worker",
        "app_id": None,
        "api_key_id": None,
    }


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
        (PermissionDeniedError("执行租约已失效"), None),
    ],
)
@pytest.mark.asyncio
async def test_abridge_app_delegation_distinguishes_connector_and_execution_failures(monkeypatch, failure, unavailable):
    """设备拒绝保留局部失败语义，执行撤权穿透 MCP 的异常包装。"""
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
    ("sandbox_state", "remote_state", "local_binding_present", "lease_lost", "expected_actions"),
    [
        ("running", "offline", True, False, ["prepare", "status", "start"]),
        ("running", "online", True, False, ["prepare"]),
        ("paused", "online", True, False, ["prepare", "status", "start"]),
        ("paused", "online", False, False, ["prepare", "status"]),
        ("paused", "online", True, True, ["prepare"]),
    ],
)
@pytest.mark.asyncio
@pytest.mark.parametrize("app", [True, False])
async def test_run_recovers_only_the_existing_browser(
    monkeypatch, sandbox_state, remote_state, local_binding_present, lease_lost, expected_actions, app
):
    """平台执行委托只做授权，只有受信回调可恢复本人或 APP 原实例。"""
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True, allow_shadow_managed_browser=True)
    scope = ActorScope("owner", "app", 1) if app else ActorScope("owner", None)
    instance = _instance(sandbox_state)
    binding = managed_browser.BrowserBinding(
        installation_id=hashlib.sha256(b"existing-vm").hexdigest(), revision=2, device_id="device", status=remote_state, key_issued=True
    )
    run = SimpleNamespace(
        app_id=scope.app_id,
        api_key_id=scope.api_key_id,
        runtime_cleanup_pending=False,
        status="running",
        worker_id="worker",
        lease_expires_at=utc_now() + timedelta(minutes=1),
    )
    actions = []

    @asynccontextmanager
    async def database():
        yield None

    expected = BrowserRequest(uid="owner", identity=instance.identity, owner=RunOwner(run_id="run", worker_id="worker"))

    async def restore(target, *, online):
        assert online == (sandbox_state == "running" and remote_state == "online")
        assert target == expected
        actions.append("prepare")
        if lease_lost:
            raise StateConflictError("Run 执行租约已失效", code="lease_lost")
        return None if online else await invoke(target)

    async def invoke(target, handoff=None):
        assert target == expected
        actions.append("start" if handoff else "status")
        if handoff:
            assert handoff == {"revision": 2, "device_id": "device", "browser_origin": settings.public_origin}
            binding.status = "online"
        return local_status()

    def local_status():
        if not local_binding_present:
            return {"status": "unbound"}
        return {
            "status": "running" if "start" in actions else "bound",
            "revision": 2,
            "device_id": "device",
            "browser_origin": settings.public_origin,
            "connected": "start" in actions,
        }

    sandbox = SimpleNamespace(
        inspect_browser=AsyncMock(return_value=instance),
        restore_browser=restore,
        browser_status=invoke,
        start_browser=invoke,
    )
    monkeypatch.setattr(managed_browser.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(managed_browser.AgentRunRepository, "get_run_for_user", AsyncMock(return_value=run))
    monkeypatch.setattr(managed_browser, "_require_actor", AsyncMock())
    monkeypatch.setattr(managed_browser, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(managed_browser, "SandboxClient", lambda: sandbox)
    read_binding = AsyncMock(return_value=binding)
    monkeypatch.setattr(managed_browser, "read_binding", read_binding)
    monkeypatch.setenv("ABRIDGE_URL", "http://ABRIDGE:8765/")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ISSUER", "https://issuer")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_CLIENT_ID", "abridge")
    monkeypatch.setattr(managed_browser, "sign_browser_request", lambda *args, **kwargs: "token")
    monkeypatch.setattr(client, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(client, "issue_abridge_delegation", AsyncMock(return_value="personal"))
    context = BaseContext(uid=scope.uid, actor_scope=scope, run_id="run", worker_id="worker")
    auth = client.AbridgeAuth("owner", settings, context=context)
    await anext(auth.async_auth_flow(httpx.Request("POST", settings.service_origin + "/mcp", json={"method": "tools/list"})))
    assert not actions
    request = managed_browser.BrowserOpen(
        subject=scope.uid,
        scope="managed" if app else "personal",
        issuer="https://issuer",
        client_id="abridge",
        installation_id=binding.installation_id,
        revision=2,
        device_id="device",
        delegated=True,
        online=remote_state == "online",
        browser_origin=settings.public_origin,
        host_context=json.dumps(dict(run_id="run", worker_id="worker", app_id=scope.app_id, api_key_id=scope.api_key_id)),
    )
    for changed in [
        dict(delegated=False),
        dict(host_context=None),
        dict(installation_id="0" * 64),
        dict(browser_origin="https://other.example"),
    ]:
        with pytest.raises((PermissionDeniedError, StateConflictError)):
            await managed_browser.prepare_browser_open(request.model_copy(update=changed))
    assert not actions
    read_binding.reset_mock()
    sandbox.inspect_browser.reset_mock()
    if lease_lost or not local_binding_present:
        with pytest.raises((StateConflictError, PermissionDeniedError)):
            await managed_browser.prepare_browser_open(request)
    else:
        await managed_browser.prepare_browser_open(request)
    # 本阶段只取一次实例。连接确认后，Server 另发只读请求复核。
    sandbox.inspect_browser.assert_awaited_once_with(scope.uid)
    read_binding.assert_not_awaited()
    assert actions == expected_actions
    if local_binding_present and not lease_lost and "status" in actions:
        for changed in [dict(revision=1), dict(device_id="other")]:
            actions.clear()
            with pytest.raises(PermissionDeniedError):
                await managed_browser.prepare_browser_open(request.model_copy(update=changed))
            assert actions == ["prepare", "status"]


@pytest.mark.asyncio
async def test_disabled_enrollment_rejects_new_personal_and_app_requests(monkeypatch):
    """关闭新登记后，个人和 APP 的登记预检都必须拒绝。已有会话打开使用受信回调。"""
    origin = "https://bridge.example"
    settings = AbridgeConnection(origin, origin, True)
    reply = dict(
        version=2,
        enabled=False,
        browser_origin=origin,
        binding=dict(installation_id="original", revision=1, device_id="browser", status="online", key_issued=True),
    )
    monkeypatch.setattr(browser_enrollment, "_request", AsyncMock(return_value=reply))
    personal = ActorScope("user", None)
    with pytest.raises(StateConflictError):
        await browser_enrollment.read_binding(personal, settings)
    with pytest.raises(StateConflictError):
        await browser_enrollment.read_binding(ActorScope("user", "app", 1), settings)


@pytest.mark.asyncio
async def test_registration_rechecks_authorization_after_instance_lookup(monkeypatch):
    """登记前的 Runner 请求返回时，吊销的 APP Key 不得再换取票据。"""
    scope = ActorScope(uid="owner", app_id="app", api_key_id=1)
    settings = AbridgeConnection("http://abridge:8765", "https://bridge.example", True, allow_shadow_managed_browser=True)
    instance = _instance("running")
    waiting, release = asyncio.Event(), asyncio.Event()
    revoked = False

    @asynccontextmanager
    async def database():
        yield None

    async def actor(db, scope):
        if revoked:
            raise PermissionDeniedError("APP Key 不可用")
        return SimpleNamespace(username="owner")

    async def lookup(uid):
        if not sandbox.prepare_browser.await_count:
            return instance
        waiting.set()
        await release.wait()
        return instance

    sandbox = SimpleNamespace(
        prepare_browser=AsyncMock(return_value=(instance, {"status": "unbound"})),
        inspect_browser=lookup,
    )
    register = AsyncMock(side_effect=AssertionError("授权已撤销，禁止登记"))
    monkeypatch.setattr(managed_browser.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(managed_browser, "_require_actor", actor)
    monkeypatch.setattr(managed_browser, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(managed_browser, "SandboxClient", lambda: sandbox)
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=None))
    monkeypatch.setattr(managed_browser, "register_browser", register)
    pending = asyncio.create_task(managed_browser.provision_managed_browser(scope))
    await asyncio.wait_for(waiting.wait(), 2)
    revoked = True
    release.set()
    with pytest.raises(PermissionDeniedError, match="Key 不可用"):
        await pending
    sandbox.prepare_browser.assert_awaited_once_with(BrowserRequest(uid=scope.uid, identity=instance.identity, owner=None))
    register.assert_not_awaited()
