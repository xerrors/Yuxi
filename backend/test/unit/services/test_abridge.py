"""验证 aBridge 凭据用途、出站地址与初始化产物。"""

import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization

from yuxi.bootstrap.abridge import initialize
from yuxi.infrastructure.runtime_settings import get_secret
from yuxi.modules.abridge.client import browser_enrollment, mcp
from yuxi.modules.abridge.config import AbridgeConfig
from yuxi.modules.abridge.integrations.sandbox import activity
from yuxi.modules.abridge.services import devices, personal_browser
from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.mcp.runtime import MCPUnavailableError
from yuxi.modules.extensions.plugins.abridge.mcp import abridge_mcp_connection
from yuxi.modules.identity.provider import ProviderConfig
from yuxi.modules.identity.services.provider import ProviderService
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest, RunOwner
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, StateConflictError, UpstreamError


def _deploy(monkeypatch, settings):
    """为当前进程设置设备服务的部署参数。"""
    monkeypatch.setenv("ABRIDGE_URL", settings.service_origin)
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", settings.public_origin)
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ENABLED", str(settings.provider_enabled).lower())


def test_service_url_has_no_database_or_public_origin_fallback(monkeypatch):
    """只有公开地址时不能发起内部请求。"""
    monkeypatch.delenv("ABRIDGE_URL", raising=False)
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ENABLED", "true")
    assert not AbridgeConfig.from_env().configured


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
def test_invalid_origin_is_rejected_before_outbound(monkeypatch, origin):
    """部署地址不合法时拒绝出站。"""
    monkeypatch.setenv("ABRIDGE_URL", origin)
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example")
    with pytest.raises(StateConflictError, match="地址配置无效"):
        AbridgeConfig.from_env()


def test_connection_normalizes_root_slashes_and_checks_public_origin(monkeypatch):
    """合法根地址不会产生双斜杠，公开地址同样必须是 origin。"""
    monkeypatch.setenv("ABRIDGE_URL", "http://abridge:8765/")
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example/")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ENABLED", "true")
    settings = AbridgeConfig.from_env()
    assert settings.configured
    assert settings.service_origin + "/mcp" == "http://abridge:8765/mcp"
    assert settings.public_origin == "https://bridge.example"
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "https://bridge.example/path")
    with pytest.raises(StateConflictError, match="地址配置无效"):
        AbridgeConfig.from_env()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://bridge.example/api/admin/users", "https://replacement.example/mcp"])
async def test_auth_only_sends_delegation_to_configured_endpoint(url):
    """出站凭据必须同时匹配部署来源与 MCP 路径。"""
    captured = AbridgeConfig("https://bridge.example", "https://bridge.example", True)
    auth = mcp.AbridgeAuth("actor", captured)
    request = httpx.Request("POST", url)
    with pytest.raises(StateConflictError):
        await anext(auth.async_auth_flow(request))
    assert "Authorization" not in request.headers
    assert "admin-private" not in repr(auth.__dict__)


def test_init_writes_persistent_independent_key_and_preserves_secrets(tmp_path, monkeypatch):
    """重复执行容器入口时保留各独立卷的持久密钥。"""
    for name in ("identity", "admin", "client", "host"):
        (tmp_path / f"abridge-{name}").mkdir()
    initialize(tmp_path, owner=os.getuid())
    first = {path: path.read_bytes() for path in tmp_path.glob("*/*")}
    initialize(tmp_path, owner=os.getuid())
    assert {path: path.read_bytes() for path in tmp_path.glob("*/*")} == first
    assert len(set(first.values())) == 4
    assert all(path.stat().st_mode & 0o777 == 0o400 and len(data) >= 32 for path, data in first.items())
    assert serialization.load_pem_private_key(first[tmp_path / "abridge-identity/provider.pem"], password=None).key_size >= 2048

    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ENABLED", "true")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE", str(tmp_path / "abridge-identity/provider.pem"))
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_CLIENT_SECRET_FILE", str(tmp_path / "abridge-client/token"))
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_CLIENT_ID", "abridge")
    for suffix in ("ISSUER", "REDIRECT_URI", "CLIENT_SECRET"):
        monkeypatch.setenv("YUXI_OIDC_PROVIDER_" + suffix, "")
    monkeypatch.setenv("YUXI_PUBLIC_URL", "https://site.example/")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_REDIRECT_ORIGIN", "https://bridge.example/")
    config = ProviderConfig.from_env()
    assert config.issuer == "https://site.example/api/auth/provider"
    assert config.redirect_uri == "https://bridge.example/api/auth/oidc/callback"


def test_explicit_abridge_secret_precedes_generated_file(tmp_path, monkeypatch):
    """旧部署使用原凭据，新部署严格读取挂载文件。"""
    key = "ABRIDGE_BROWSER_HOST_TOKEN"
    secret = tmp_path / "token"
    monkeypatch.setenv(f"{key}_FILE", str(secret))
    monkeypatch.setenv(key, "existing")
    assert get_secret(key) == "existing"
    monkeypatch.setenv(key, "")
    with pytest.raises(FileNotFoundError):
        get_secret(key)
    secret.write_text("generated")
    assert get_secret(key) == "generated"


@pytest.mark.asyncio
async def test_unconfigured_device_list_never_signs(monkeypatch):
    """部署不完整时不签发委托或发起请求。"""
    monkeypatch.delenv("ABRIDGE_URL", raising=False)
    issue = AsyncMock()
    monkeypatch.setattr(ProviderService, "issue_delegation", issue)
    result = await devices.personal_devices("owner")
    assert result["state"] == "not_configured" and not result["configured"] and result["devices"] == []
    issue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, '{"devices":[]}', "ready"),
        (401, "", "login_required"),
        (404, "", "升级"),
        (503, "private", "不可用"),
        (302, "", "不可用"),
        (200, "<html>", "不可用"),
        (200, '{"devices":[{"id":42}]}', "不可用"),
        (None, "", "不可用"),
    ],
)
async def test_platform_device_query_has_no_fallback(monkeypatch, status, body, expected):
    """登录、空授权与上游故障分别表达，禁止跟随跳转或回退到其他凭据和接口。"""
    settings = AbridgeConfig("http://abridge:8765", "https://bridge.example", True)
    _deploy(monkeypatch, settings)
    issue = AsyncMock(return_value="readonly")
    monkeypatch.setattr(ProviderService, "issue_delegation", issue)
    calls = []

    async def respond(self, request):
        calls.append((request.method, str(request.url), request.headers["Authorization"]))
        if status is None:
            raise httpx.ReadTimeout("private")
        return httpx.Response(status, text=body, headers={"Location": "/api/devices"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    if expected in {"ready", "login_required"}:
        assert await devices.personal_devices("owner") == {
            "state": expected,
            "configured": True,
            "management_url": "https://bridge.example/api/auth/oidc/login",
            "devices": [],
        }
    else:
        with pytest.raises(UpstreamError, match=expected) as error:
            await devices.personal_devices("owner")
        assert error.value.code == "abridge_unavailable" and "private" not in str(error.value)
    issue.assert_awaited_once_with(
        "owner", audience="https://bridge.example/api/platform/devices", purpose="abridge-devices-read", scope="devices:read"
    )
    assert calls == [("GET", "http://abridge:8765/api/platform/devices", "Bearer readonly")]


@pytest.fixture
def platform_device():
    """平台列表包含全部展示字段，未上报的平台和心跳以 null 表示。"""
    return {"id": "one", "name": "电脑", "kind": "computer", "status": "online", "paused": False, "platform": None, "last_seen": None}


@pytest.mark.parametrize("field", ["paused", "last_seen", "platform"])
def test_incomplete_platform_device_is_rejected(platform_device, field):
    """缺少状态字段的响应不能被补成未暂停等正常状态。"""
    from pydantic import ValidationError

    del platform_device[field]
    with pytest.raises(ValidationError):
        devices.DeviceList.model_validate({"devices": [platform_device]})


@pytest.mark.parametrize("last_seen", [None, 1730000000, 1730000000.125])
def test_device_last_seen_preserves_numeric_timestamp(platform_device, last_seen):
    """设备心跳时间支持整数和小数秒，不截断远端精度。"""
    result = devices.DeviceList.model_validate({"devices": [platform_device | {"last_seen": last_seen}]}).model_dump()
    assert result["devices"][0]["last_seen"] == last_seen


@pytest.mark.parametrize("platform", [None, "macOS", "Windows 11", "Android 15", "Browser", "Linux"])
def test_device_platform_is_preserved_for_display(platform_device, platform):
    """平台来自远端设备，不因展示投影丢失或限制未知系统。"""
    result = devices.DeviceList.model_validate({"devices": [platform_device | {"platform": platform}]}).model_dump()
    assert result["devices"][0]["platform"] == platform


@pytest.mark.parametrize("field,value", [("paused", "false"), ("name", None), ("id", 123), ("last_seen", "1730000000.125")])
def test_device_wire_values_are_not_coerced(platform_device, field, value):
    """远端类型错误不得被转换成貌似有效的设备状态。"""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        devices.DeviceList.model_validate({"devices": [platform_device | {field: value}]})


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "key_issued"), [("yes", True), (True, "on")])
async def test_read_binding_rejects_malformed_protocol_flags(monkeypatch, enabled, key_issued):
    """上游协议中的非布尔值不能确认部署可用或凭据已兑换。"""
    origin = "https://bridge.example"
    binding = {"installation_id": "vm", "revision": 1, "device_id": "browser", "status": "online", "key_issued": key_issued}
    reply = {"version": 2, "enabled": enabled, "browser_origin": origin, "binding": binding}
    monkeypatch.setattr(browser_enrollment, "_request", AsyncMock(return_value=reply))
    with pytest.raises(UpstreamError) as rejected:
        await browser_enrollment.read_binding("user", AbridgeConfig(origin, origin, True))
    assert rejected.value.code == "abridge_managed_browser_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("public_origin,enabled", [("", True), ("https://bridge.example", False)])
async def test_incomplete_configuration_blocks_connection_and_auth(monkeypatch, public_origin, enabled):
    """公开来源缺失或关闭签发时，直接连接与认证对象都不能继续出站。"""
    captured = AbridgeConfig("http://abridge:8765", public_origin, enabled)
    _deploy(monkeypatch, captured)
    with pytest.raises(StateConflictError, match="未配置"):
        await abridge_mcp_connection(uid="actor")
    request = httpx.Request("POST", captured.service_origin + "/mcp")
    with pytest.raises(StateConflictError, match="未配置"):
        await anext(mcp.AbridgeAuth("actor", captured).async_auth_flow(request))
    assert "Authorization" not in request.headers


@pytest.mark.parametrize("origin", ["https://user@bridge.example", "https://bridge.example/admin", "https://bridge.example?mode=test"])
def test_pause_check_rejects_invalid_service_origin(monkeypatch, origin):
    """Runner 不向带账号、路径或查询的地址发送专用凭据。"""
    monkeypatch.setenv("ABRIDGE_URL", origin)
    monkeypatch.setenv("ABRIDGE_BROWSER_HOST_TOKEN", "x" * 32)
    with pytest.raises(RuntimeError, match="服务地址"):
        activity.browser_pause_checks()


def test_browser_pause_check_requires_explicit_idle(monkeypatch):
    """仅明确的空闲答复允许休眠，未接入 aBridge 时无需查询。"""
    monkeypatch.delenv("ABRIDGE_BROWSER_HOST_TOKEN", raising=False)
    monkeypatch.delenv("ABRIDGE_BROWSER_HOST_TOKEN_FILE", raising=False)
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
    monkeypatch.delenv("ABRIDGE_ALLOW_INSECURE_HTTP", raising=False)
    _deploy(monkeypatch, AbridgeConfig("http://abridge:8765", "https://bridge.example", True))
    assert AbridgeConfig.for_browser().browser_configured
    monkeypatch.setenv("ABRIDGE_PUBLIC_ORIGIN", "http://bridge.example")
    assert not AbridgeConfig.from_env().browser_configured
    with pytest.raises(StateConflictError) as denied:
        AbridgeConfig.for_browser()
    assert denied.value.code == "abridge_managed_browser_invalid_origin"
    monkeypatch.setenv("ABRIDGE_ALLOW_INSECURE_HTTP", "true")
    assert AbridgeConfig.for_browser().browser_configured


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"error": "invalid"}, {"status": "running"}])
async def test_browser_client_requires_a_complete_status(payload):
    """回执损坏和缺少绑定均不能报告已连接。"""
    browser = SimpleNamespace(browser_status=AsyncMock(return_value=payload))
    with pytest.raises(UpstreamError) as failure:
        await personal_browser.browser_status(browser, BrowserRequest(uid="owner", identity=_instance("running").identity, owner=None))
    assert failure.value.code == "sandbox_service_unavailable"


def _instance(state):
    """模拟仅有安装摘要的 Runner 公开身份。"""
    return BrowserInstance(identity="1" * 64, installation_id=hashlib.sha256(b"existing-vm").hexdigest(), state=state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "remote", "expected"),
    [
        ("running", "online", "authorized"),
        ("running", "offline", "authorized"),
        ("paused", "offline", "authorized"),
        ("paused", "online", "authorized"),
        ("running", "paused", "paused"),
        (None, "revoked", "revoked"),
        (None, "online", "reauthorize"),
        ("unsupported", "online", "unavailable"),
    ],
)
async def test_personal_browser_status_reads_registered_device_without_guest_commands(monkeypatch, state, remote, expected):
    """不把休眠和离线当作授权失效，也不能绕过设备暂停和撤权。"""
    settings = AbridgeConfig("http://abridge:8765", "https://bridge.example", True)
    binding = browser_enrollment.BrowserBinding(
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
    monkeypatch.setattr(personal_browser.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(
        personal_browser.UserRepository,
        "get_by_uid",
        AsyncMock(return_value=SimpleNamespace(user_kind="human", is_deleted=False, is_login_locked=lambda: False, username="owner")),
    )
    _deploy(monkeypatch, settings)
    client = SimpleNamespace(inspect_browser=AsyncMock(return_value=_instance(state) if state else None))
    if state == "unsupported":
        client.inspect_browser.side_effect = StateConflictError("不支持", code="abridge_managed_browser_requires_cube")
    monkeypatch.setattr(personal_browser, "SandboxClient", lambda: client)
    monkeypatch.setattr(personal_browser, "read_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(personal_browser, "browser_status", guest)

    result = await personal_browser.personal_browser_status("owner")
    assert result.status == expected
    assert result.device_id == ("browser" if expected in {"authorized", "paused"} else None)
    client.inspect_browser.assert_awaited_once_with("owner")
    guest.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_run_signs_host_context(monkeypatch):
    """个人会话携带 Run 和 Worker 身份，仍签发普通委托。"""
    settings = AbridgeConfig("http://abridge:8765", "https://bridge.example", True)
    context = BaseContext(
        uid="owner",
        actor_scope=ActorScope(uid="owner", app_id=None),
        run_id="run",
        worker_id="worker",
    )
    _deploy(monkeypatch, settings)
    issue = AsyncMock(return_value="fixture-platform-token")
    monkeypatch.setattr(ProviderService, "issue_delegation", issue)

    config = await abridge_mcp_connection(uid=context.uid, context=context)
    request = httpx.Request("POST", config["url"])
    authenticated = await anext(config["auth"].async_auth_flow(request))

    assert authenticated.headers["Authorization"] == "Bearer fixture-platform-token"
    assert issue.await_args.args == ("owner",)
    assert issue.await_args.kwargs["audience"] == settings.public_origin + "/mcp"
    assert issue.await_args.kwargs["purpose"] == "abridge-delegation"
    assert json.loads(issue.await_args.kwargs["host_context"]) == {
        "run_id": "run",
        "worker_id": "worker",
        "api_key_id": None,
    }


@pytest.mark.asyncio
async def test_abridge_rejects_app_run_before_issuing_personal_delegation(monkeypatch):
    """即使有完整的 Run 和执行者，APP 也不能借用个人设备。"""
    context = BaseContext(uid="actor", actor_scope=ActorScope("actor", "app", 1), run_id="run", worker_id="worker")
    issue = AsyncMock()
    monkeypatch.setattr(ProviderService, "issue_delegation", issue)
    with pytest.raises(MCPUnavailableError, match="仅供个人用户"):
        await abridge_mcp_connection(uid="actor", context=context)
    with pytest.raises(PermissionDeniedError, match="执行身份"):
        await abridge_mcp_connection(uid="other", context=context)
    issue.assert_not_awaited()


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
async def test_run_recovers_only_the_existing_browser(
    monkeypatch, sandbox_state, remote_state, local_binding_present, lease_lost, expected_actions
):
    """平台执行委托只做授权，只有受信回调可恢复本人原实例。"""
    settings = AbridgeConfig("http://abridge:8765", "https://bridge.example", True)
    scope = ActorScope("owner", None)
    instance = _instance(sandbox_state)
    binding = browser_enrollment.BrowserBinding(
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
    monkeypatch.setattr(personal_browser.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(personal_browser.AgentRunRepository, "get_run_for_user", AsyncMock(return_value=run))
    monkeypatch.setattr(
        personal_browser.UserRepository,
        "get_by_uid",
        AsyncMock(return_value=SimpleNamespace(user_kind="human", is_deleted=False, is_login_locked=lambda: False, username="owner")),
    )
    _deploy(monkeypatch, settings)
    monkeypatch.setattr(personal_browser, "SandboxClient", lambda: sandbox)
    read_binding = AsyncMock(return_value=binding)
    monkeypatch.setattr(personal_browser, "read_binding", read_binding)
    monkeypatch.setenv("ABRIDGE_URL", "http://ABRIDGE:8765/")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_ISSUER", "https://issuer")
    monkeypatch.setenv("YUXI_OIDC_PROVIDER_CLIENT_ID", "abridge")
    monkeypatch.setattr(ProviderService, "issue_delegation", AsyncMock(return_value="personal"))
    context = BaseContext(uid=scope.uid, actor_scope=scope, run_id="run", worker_id="worker")
    auth = (await abridge_mcp_connection(uid="owner", context=context))["auth"]
    await anext(auth.async_auth_flow(httpx.Request("POST", settings.service_origin + "/mcp", json={"method": "tools/list"})))
    assert not actions
    request = personal_browser.BrowserOpen(
        subject=scope.uid,
        scope="personal",
        issuer="https://issuer",
        client_id="abridge",
        installation_id=binding.installation_id,
        revision=2,
        device_id="device",
        delegated=True,
        online=remote_state == "online",
        browser_origin=settings.public_origin,
        host_context=json.dumps(dict(run_id="run", worker_id="worker", api_key_id=scope.api_key_id)),
    )
    for changed in [
        dict(delegated=False),
        dict(host_context=None),
        dict(installation_id="0" * 64),
        dict(browser_origin="https://other.example"),
    ]:
        with pytest.raises((PermissionDeniedError, StateConflictError)):
            await personal_browser.prepare_browser_open(request.model_copy(update=changed))
    assert not actions
    read_binding.reset_mock()
    sandbox.inspect_browser.reset_mock()
    if lease_lost or not local_binding_present:
        with pytest.raises((StateConflictError, PermissionDeniedError)):
            await personal_browser.prepare_browser_open(request)
    else:
        await personal_browser.prepare_browser_open(request)
    # 本阶段只取一次实例。连接确认后，Server 另发只读请求复核。
    sandbox.inspect_browser.assert_awaited_once_with(scope.uid)
    read_binding.assert_not_awaited()
    assert actions == expected_actions
    if local_binding_present and not lease_lost and "status" in actions:
        for changed in [dict(revision=1), dict(device_id="other")]:
            actions.clear()
            with pytest.raises(PermissionDeniedError):
                await personal_browser.prepare_browser_open(request.model_copy(update=changed))
            assert actions == ["prepare", "status"]


@pytest.mark.asyncio
async def test_disabled_enrollment_rejects_new_personal_requests(monkeypatch):
    """关闭新登记后，个人登记预检必须拒绝。已有会话打开使用受信回调。"""
    origin = "https://bridge.example"
    settings = AbridgeConfig(origin, origin, True)
    reply = dict(
        version=2,
        enabled=False,
        browser_origin=origin,
        binding=dict(installation_id="original", revision=1, device_id="browser", status="online", key_issued=True),
    )
    monkeypatch.setattr(browser_enrollment, "_request", AsyncMock(return_value=reply))
    with pytest.raises(StateConflictError):
        await browser_enrollment.read_binding("user", settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [True, False])
async def test_explicit_repair_requires_published_binding_without_polling(monkeypatch, published):
    """本地绑定丢失后，只有客户端与最终登记版本一致才能报告授权成功。设备可以离线。"""
    origin = "https://bridge.example"
    _deploy(monkeypatch, AbridgeConfig(origin, origin, True))
    instance = _instance("running")
    old = browser_enrollment.BrowserBinding(
        installation_id=instance.installation_id, device_id="original", revision=1, key_issued=True, status="offline"
    )
    candidate = old.model_copy(update={"revision": 2, "key_issued": False, "bootstrap_token": "a" * 43})
    final = old.model_copy(update={"revision": 2}) if published else old
    read = AsyncMock(side_effect=[old, final])
    register = AsyncMock(return_value=candidate)
    client = SimpleNamespace(
        inspect_browser=AsyncMock(return_value=instance),
        browser_status=AsyncMock(return_value={"status": "unbound"}),
        start_browser=AsyncMock(return_value=dict(status="running", browser_origin=origin, device_id="original", revision=2)),
    )
    monkeypatch.setattr(personal_browser, "SandboxClient", lambda: client)
    monkeypatch.setattr(personal_browser, "_require_access", AsyncMock(return_value="owner"))
    monkeypatch.setattr(personal_browser, "read_binding", read)
    monkeypatch.setattr(personal_browser, "register_browser", register)
    request = personal_browser.authorize_personal_browser("owner", browser_token=instance.identity)
    if published:
        assert (await request).status == "authorized"
    else:
        with pytest.raises(StateConflictError) as stale:
            await request
        assert stale.value.code == "abridge_managed_browser_stale"
    assert register.await_args.kwargs["replace"] is True
    assert read.await_count == 2
    client.browser_status.assert_awaited_once()
    client.start_browser.assert_awaited_once()
