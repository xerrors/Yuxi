"""查看网关的绑定授权、私有执行与 Cube 数据面目标边界。"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cubesandbox import Config
from pydantic import ValidationError

from yuxi.modules.sandbox.cube.adapter import CubeAdapter, Environment
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.repositories.environments import RegisteredSandbox
from yuxi.modules.extensions.plugins.abridge import browser_view
from yuxi.modules.extensions.plugins.abridge.browser_enrollment import BrowserBinding
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection
from yuxi.modules.extensions.plugins.abridge.service import DeviceList
from yuxi.shared.errors import PermissionDeniedError, StateConflictError, UpstreamError


@pytest.fixture
def access(monkeypatch):
    """外部事实分别设置，预期绑定不由被测投影生成。"""

    @asynccontextmanager
    async def database():
        """单元测试不访问持久服务。"""
        yield None

    settings = AbridgeConnection("http://bridge:8765", "https://bridge.example", True)
    binding = BrowserBinding(
        installation_id=hashlib.sha256(b"cube-one").hexdigest(),
        revision=3,
        device_id="device-one",
        status="online",
        key_issued=True,
    )
    device = {"id": "device-one", "status": "online", "capabilities": ["browser"], "paused": False}
    provider = SimpleNamespace(backend="cube", run_guest_program=Mock(), run_browser_view_program=Mock())
    sandbox = AsyncMock(return_value=RegisteredSandbox(7, "cube-one", "running"))
    monkeypatch.setattr(browser_view.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(browser_view, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(browser_view, "registered_sandbox", sandbox)
    monkeypatch.setattr(browser_view, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(browser_view, "read_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(browser_view, "personal_devices", AsyncMock(return_value={"state": "ready", "devices": [device]}))
    identity = browser_view.BrowserViewIdentity("owner", (7, "cube-one"), settings, "device-one", 3)
    return SimpleNamespace(settings=settings, binding=binding, device=device, provider=provider, sandbox=sandbox, identity=identity)


@pytest.mark.asyncio
async def test_authorization_uses_own_registered_instance_and_current_grant(access):
    """身份来自数据库登记和本人授权，不从任意目标参数构造。"""
    assert await browser_view.authorize_browser_view("owner") == access.identity
    access.sandbox.assert_awaited_once_with(None, "owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("id", "other-device"), ("capabilities", []), ("status", "offline"), ("paused", True)])
async def test_missing_current_browser_grant_fails_closed(access, field, value):
    """在线展示标签不能替代当前 browser 能力授权。"""
    access.device[field] = value
    with pytest.raises(PermissionDeniedError, match="未获授权"):
        await browser_view.authorize_browser_view("owner")
    access.provider.run_guest_program.assert_not_called()
    access.provider.run_browser_view_program.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("key_issued", False), ("installation_id", "other-cube-hash"), ("status", "offline")])
async def test_incomplete_or_foreign_binding_is_not_ready(access, field, value):
    """同名设备、旧安装和未兑换票据都不能进入 guest。"""
    setattr(access.binding, field, value)
    with pytest.raises(StateConflictError, match="未就绪"):
        await browser_view.authorize_browser_view("owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["paused", "revoked"])
async def test_remote_binding_pause_and_revocation_are_enforced(access, state):
    """仍存在于设备列表的绑定也必须通过 aBridge 当前状态检查。"""
    access.binding.status = state
    with pytest.raises((StateConflictError, PermissionDeniedError)):
        await browser_view.authorize_browser_view("owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", [None, RegisteredSandbox(7, "cube-one", "paused"), RegisteredSandbox(7, "cube-one", "failed")])
async def test_view_never_creates_or_wakes_a_sandbox(access, sandbox):
    """查看仅接受已经运行的实例。"""
    access.sandbox.return_value = sandbox
    with pytest.raises(StateConflictError, match="请先连接"):
        await browser_view.authorize_browser_view("owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["cube", "configuration", "binding", "grant"])
async def test_missing_prerequisites_fail_before_private_guest(access, monkeypatch, missing):
    """缺少部署、绑定或授权事实时不能凭设备外观继续。"""
    if missing == "cube":
        access.provider.backend = "container"
    elif missing == "configuration":
        monkeypatch.setattr(browser_view, "connection_settings", AsyncMock(return_value=AbridgeConnection("", "", False)))
    elif missing == "binding":
        monkeypatch.setattr(browser_view, "read_binding", AsyncMock(return_value=None))
    else:
        monkeypatch.setattr(browser_view, "personal_devices", AsyncMock(return_value={"state": "login_required", "devices": []}))
    with pytest.raises((StateConflictError, PermissionDeniedError)):
        await browser_view.authorize_browser_view("owner")
    access.provider.run_guest_program.assert_not_called()
    access.provider.run_browser_view_program.assert_not_called()


@pytest.mark.asyncio
async def test_generation_binding_revision_and_configuration_are_pinned(access, monkeypatch):
    """授权仍可用但版本更替，旧流也必须终止。"""
    access.sandbox.return_value = RegisteredSandbox(8, "cube-one", "running")
    with pytest.raises(StateConflictError, match="已改变"):
        await browser_view.authorize_browser_view("owner", access.identity)
    access.sandbox.return_value = RegisteredSandbox(7, "cube-one", "running")
    access.binding.revision = 4
    with pytest.raises(StateConflictError, match="已改变"):
        await browser_view.authorize_browser_view("owner", access.identity)
    access.binding.revision = 3
    monkeypatch.setattr(
        browser_view, "connection_settings", AsyncMock(return_value=AbridgeConnection("http://replacement", "https://bridge.example", True))
    )
    with pytest.raises(StateConflictError, match="已改变"):
        await browser_view.authorize_browser_view("owner", access.identity)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["connect", "status", "takeover", "release", "heartbeat", "disconnect"])
async def test_guest_protocol_uses_fixed_private_stdin_and_never_projects_token(access, action):
    """只有连接和续租延长空闲时间，所有响应都丢弃内部字段。"""
    payload = {"instance_id": "instance-one", "connection_id": "connection-one", "mode": "agent"}
    handoff = action in {"takeover", "release"}
    execute = access.provider.run_guest_program if handoff else access.provider.run_browser_view_program
    execute.return_value = (0, json.dumps(payload | {"token": "guest-secret", "endpoint": "private"}).encode())
    expected = None if action == "connect" else browser_view.BrowserViewState(**payload)
    result = await browser_view._guest(access.provider, access.identity, action, expected)
    assert result.model_dump() == payload
    assert "guest-secret" not in repr(result)
    args, kwargs = execute.call_args
    assert args == ("owner", 7 if handoff else (7, "cube-one"))
    assert kwargs["user"] == "managed-browser"
    assert kwargs["command"] == "/usr/local/bin/python3"
    assert kwargs["arguments"] == ["-I", "/opt/yuxi-managed-browser/browser_view.py", "request"]
    assert kwargs["timeout"] == (45 if action in {"takeover", "release"} else 4)
    assert kwargs.get("touch_idle", False) == (action in {"connect", "heartbeat"})
    request = json.loads(kwargs["stdin_data"])
    assert request == {
        "binding": {"device_id": "device-one", "revision": 3, "browser_origin": "https://bridge.example"},
        "action": action,
        **({} if action == "connect" else {"instance_id": "instance-one", "connection_id": "connection-one"}),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["takeover", "release"])
async def test_short_provider_contention_retries_before_guest_side_effect(access, action):
    """短暂生命周期锁争用不会丢失请求，成功响应仍来自 guest。"""
    payload = {"instance_id": "instance-one", "connection_id": "connection-one", "mode": "requesting"}
    access.provider.run_guest_program.side_effect = [
        StateConflictError("busy", code="sandbox_busy"),
        StateConflictError("busy", code="sandbox_busy"),
        (0, json.dumps(payload | {"token": "private"}).encode()),
    ]
    expected = None if action == "connect" else browser_view.BrowserViewState(**payload)
    async with asyncio.timeout(1):
        result = await browser_view._guest(access.provider, access.identity, action, expected)
    assert result.model_dump() == payload
    assert access.provider.run_guest_program.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [StateConflictError("changed", code="sandbox_changed"), UpstreamError("unconfirmed", code="sandbox_service_unavailable")],
)
async def test_provider_failures_other_than_busy_are_not_retried(access, failure):
    """已执行但未确认的失败和身份变化不能重放控制副作用。"""
    access.provider.run_guest_program.side_effect = failure
    with pytest.raises(type(failure)) as raised:
        await browser_view.control_browser_view("owner", "instance", "connection", "takeover")
    assert raised.value is failure
    access.provider.run_guest_program.assert_called_once()


@pytest.mark.asyncio
async def test_busy_retry_does_not_restart_authorization_deadline(access, monkeypatch):
    """授权已消耗的时间不能被 busy 重试重置，窗口结束后不再执行。"""
    monkeypatch.setattr(browser_view, "HANDOFF_SECONDS", 0.25)
    authorize = browser_view.authorize_browser_view

    async def slow_authorize(*args, **kwargs):
        """让授权消耗大部分原有预算。"""
        await asyncio.sleep(0.18)
        return await authorize(*args, **kwargs)

    monkeypatch.setattr(browser_view, "authorize_browser_view", slow_authorize)
    access.provider.run_guest_program.side_effect = StateConflictError("busy", code="sandbox_busy")
    with pytest.raises(UpstreamError, match="暂时不可用"):
        await browser_view.control_browser_view("owner", "instance", "connection", "takeover")
    access.provider.run_guest_program.assert_called_once()
    await asyncio.sleep(0.12)
    access.provider.run_guest_program.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,output,error,message",
    [
        (2, b"", StateConflictError, "运行环境需要升级浏览器查看组件"),
        (127, b"", StateConflictError, "运行环境需要升级浏览器查看组件"),
        (1, b'{"error":{"code":"stale_instance"}}', StateConflictError, "已失效"),
        (1, b'{"error":{"code":"stale_connection"}}', StateConflictError, "已失效"),
        (1, b'{"error":{"code":"stale_binding"}}', StateConflictError, "已失效"),
        (1, b'{"error":{"code":"viewer_unavailable","message":"private-secret"}}', UpstreamError, "未确认"),
        (1, b'{"error":{"code":"sandbox_busy"}}', UpstreamError, "未确认"),
        (0, b'{"token":"private-secret"}', UpstreamError, "未确认"),
        (0, b"[]", UpstreamError, "未确认"),
    ],
)
async def test_guest_errors_are_clear_and_never_echo_untrusted_output(access, code, output, error, message):
    """旧模板与失效连接是冲突，服务故障不泄露 guest 输出。"""
    access.provider.run_browser_view_program.return_value = (code, output)
    with pytest.raises(error, match=message) as raised:
        await browser_view._guest(access.provider, access.identity, "connect")
    assert "private-secret" not in str(raised.value)
    access.provider.run_browser_view_program.assert_called_once()


@pytest.mark.asyncio
async def test_unconfirmed_handoff_is_a_conflict_not_a_service_failure(access):
    """排空超时或交还未确认必须可重试地表达，而不是伪装成服务不可用。"""
    expected = browser_view.BrowserViewState(instance_id="instance-one", connection_id="connection-one", mode="agent")
    access.provider.run_guest_program.return_value = (1, b'{"error":"handoff_unconfirmed"}')
    with pytest.raises(StateConflictError, match="未确认") as raised:
        await browser_view._guest(access.provider, access.identity, "takeover", expected)
    assert raised.value.code == "browser_view_handoff_unconfirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["takeover", "release"])
async def test_control_side_effects_recheck_the_device_grant(access, action):
    """改变控制权的动作必须复核当前设备授权。"""
    payload = {"instance_id": "instance-one", "connection_id": "connection-one", "mode": "agent"}
    access.provider.run_guest_program.return_value = (0, json.dumps(payload).encode())

    await browser_view.control_browser_view("owner", "instance-one", "connection-one", action)

    browser_view.personal_devices.assert_awaited_once_with("owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("same_connection", [True, False])
async def test_renewal_revalidates_same_connection_once_across_handoff(access, same_connection):
    """输入代次变更只允许复核原连接，持续失效仍然断流。"""
    state = browser_view.BrowserViewState(instance_id="instance-one", connection_id="connection-one", mode="agent")
    stale = (1, b'{"error":{"code":"stale_connection"}}')
    ready = (0, json.dumps(state.model_dump() | {"mode": "human"}).encode())
    execute = access.provider.run_browser_view_program
    execute.side_effect = [stale, ready if same_connection else stale]
    authorize = AsyncMock(return_value="owner")
    if same_connection:
        result = await browser_view._renew(access.provider, access.identity, state, authorize)
        assert result.mode == "human"
    else:
        with pytest.raises(StateConflictError, match="已失效"):
            await browser_view._renew(access.provider, access.identity, state, authorize)
    assert execute.call_count == 2 and execute.call_args_list[0] == execute.call_args_list[1]


@pytest.mark.asyncio
async def test_renewal_still_fails_closed_when_the_login_identity_changed(access):
    """跳过设备授权复查时，登录身份变化仍然立即终止观看。"""
    state = browser_view.BrowserViewState(instance_id="instance-one", connection_id="connection-one", mode="agent")

    with pytest.raises(PermissionDeniedError, match="登录身份已改变"):
        await browser_view._renew(access.provider, access.identity, state, AsyncMock(return_value="someone-else"), recheck_grant=False)

    access.provider.run_browser_view_program.assert_not_called()


@pytest.mark.asyncio
async def test_guest_ticket_cannot_inject_websocket_headers(access):
    """私有票据仍是协议输入，换行不能进入出站 Authorization。"""
    payload = {"instance_id": "instance", "connection_id": "connection", "mode": "agent", "token": "secret\r\nInjected: value"}
    access.provider.run_browser_view_program.return_value = (0, json.dumps(payload).encode())
    with pytest.raises(UpstreamError, match="未确认"):
        await browser_view._guest(access.provider, access.identity, "connect")


@pytest.mark.asyncio
async def test_guest_cannot_replace_expected_instance_or_connection(access):
    """即使 guest 返回成功，也不能悄悄切换已有会话。"""
    expected = browser_view.BrowserViewState(instance_id="old", connection_id="connection", mode="agent")
    for changed in ({"instance_id": "new"}, {"connection_id": "new"}):
        access.provider.run_browser_view_program.return_value = (0, json.dumps(expected.model_dump() | changed).encode())
        with pytest.raises(StateConflictError, match="已失效"):
            await browser_view._guest(access.provider, access.identity, "heartbeat", expected)


def test_device_capabilities_are_preserved_and_missing_means_no_browser():
    """展示模型保留安全能力字段，不能从 kind 推断权限。"""
    device = {"id": "d", "name": "n", "kind": "browser", "status": "online"}
    assert DeviceList.model_validate({"devices": [device]}).devices[0].capabilities == []
    assert DeviceList.model_validate({"devices": [device | {"capabilities": ["browser"]}]}).devices[0].capabilities == ["browser"]
    with pytest.raises(ValidationError):
        DeviceList.model_validate({"devices": [device | {"capabilities": "browser"}]})


def test_provider_endpoint_checks_exact_identity_without_preparing_vm():
    """运行代次和 sandbox_id 都必须匹配，不能用当前新实例代替旧流。"""

    @contextmanager
    def connection():
        """查看端点不申请生命周期锁。"""
        yield object()

    row = {"generation": 7, "sandbox_id": "cube-one", "state": "running", "traffic_token": "traffic", "envd_token": "envd"}
    repository = SimpleNamespace(connect=connection, environment=Mock(return_value=row))
    adapter = Mock()
    provider = CubeSandboxProvider(adapter, repository)
    for expected in ((8, "cube-one"), (7, "another")):
        with pytest.raises(StateConflictError, match="已改变"):
            provider.browser_view_endpoint("owner", expected=expected)
    adapter.browser_view_endpoint.assert_not_called()
    provider.browser_view_endpoint("owner", expected=(7, "cube-one"))
    adapter.browser_view_endpoint.assert_called_once_with(Environment("cube-one", "traffic", "envd"))
    adapter.connect.assert_not_called()


def test_cube_endpoint_uses_virtual_host_but_fixed_proxy_destination(monkeypatch):
    """WebSocket 不使用 SDK HTTP transport，数据面凭据仍留在后端。"""
    adapter = CubeAdapter(Config(api_url="https://cube.internal", proxy_node_ip="192.0.2.3", proxy_port=18080, api_key="cube-key"))
    monkeypatch.setattr(adapter, "_control", Mock(return_value={"sandboxID": "cube-one", "state": "running", "domain": "cube.test"}))
    endpoint = adapter.browser_view_endpoint(Environment("cube-one", "traffic-secret", "envd-secret"))
    assert endpoint == {
        "uri": "ws://6081-cube-one.cube.test/view",
        "host": "192.0.2.3",
        "port": 18080,
        "additional_headers": {"X-API-Key": "cube-key", "e2b-traffic-access-token": "traffic-secret"},
    }
    assert "envd-secret" not in str(endpoint)
