"""查看网关的绑定授权、私有执行与 Cube 数据面目标边界。"""

import json
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cubesandbox import Config
from pydantic import ValidationError

from yuxi.modules.agents.services import sandbox_browser as browser_view
from yuxi.modules.sandbox.cube.adapter import CubeAdapter, Environment
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.repositories.environments import RegisteredSandbox
from yuxi.modules.extensions.plugins.abridge.service import DeviceList
from yuxi.shared.errors import PermissionDeniedError, StateConflictError, UpstreamError


@pytest.fixture
def access(monkeypatch):
    """外部事实分别设置，预期绑定不由被测投影生成。"""

    @asynccontextmanager
    async def database():
        """单元测试不访问持久服务。"""
        yield None

    provider = SimpleNamespace(backend="cube", run_guest_program=Mock(), run_on_running_instance=Mock())
    sandbox = AsyncMock(return_value=RegisteredSandbox(7, "cube-one", "running"))
    monkeypatch.setattr(browser_view.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(browser_view, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(browser_view, "registered_sandbox", sandbox)
    identity = browser_view.BrowserViewIdentity("owner", (7, "cube-one"))
    return SimpleNamespace(provider=provider, sandbox=sandbox, identity=identity)


@pytest.mark.asyncio
async def test_authorization_uses_own_registered_instance(access):
    """身份来自数据库的 Cube 登记。"""
    assert await browser_view.read_browser_identity("owner") == access.identity
    access.sandbox.assert_awaited_once_with(None, "owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", [None, RegisteredSandbox(7, "cube-one", "paused"), RegisteredSandbox(7, "cube-one", "failed")])
async def test_view_never_creates_or_wakes_a_sandbox(access, sandbox):
    """查看仅接受已经运行的实例。"""
    access.sandbox.return_value = sandbox
    with pytest.raises(StateConflictError, match="请先连接"):
        await browser_view.read_browser_identity("owner")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,output,error,message",
    [
        (2, b"", StateConflictError, "运行环境需要升级浏览器查看组件"),
        (127, b"", StateConflictError, "运行环境需要升级浏览器查看组件"),
        (1, b'{"status":"failed","error":{"code":"stale_instance"}}', StateConflictError, "已失效"),
        (1, b'{"status":"failed","error":{"code":"stale_connection"}}', StateConflictError, "已失效"),
        (1, b'{"status":"failed","error":{"code":"browser_not_started"}}', StateConflictError, "请先连接"),
        (1, b'{"status":"failed","error":{"code":"viewer_unavailable","message":"private-secret"}}', UpstreamError, "未确认"),
        (1, b'{"status":"failed","error":{"code":"sandbox_busy"}}', UpstreamError, "未确认"),
        # 只在 guest decoder 保留已部署旧 guest 的两种 string error 外壳。
        (1, b'{"status":"failed","error":"stale_connection"}', StateConflictError, "已失效"),
        (1, b'{"error":"browser_not_started"}', StateConflictError, "请先连接"),
        (0, b'{"token":"private-secret"}', UpstreamError, "未确认"),
        (0, b"[]", UpstreamError, "未确认"),
    ],
)
async def test_guest_errors_are_clear_and_never_echo_untrusted_output(access, code, output, error, message):
    """旧模板与失效连接是冲突，服务故障不泄露 guest 输出。"""
    access.provider.run_on_running_instance.return_value = (code, output)
    with pytest.raises(error, match=message) as raised:
        await browser_view._guest(access.provider, access.identity, "connect")
    assert "private-secret" not in str(raised.value)
    access.provider.run_on_running_instance.assert_called_once()


@pytest.mark.asyncio
async def test_renewal_still_fails_closed_when_the_login_identity_changed(access):
    """跳过设备授权复查时，登录身份变化仍然立即终止观看。"""
    state = browser_view.BrowserViewState(instance_id="instance-one", connection_id="connection-one", mode="agent")

    with pytest.raises(PermissionDeniedError, match="登录身份已改变"):
        await browser_view._renew(access.provider, access.identity, state, AsyncMock(return_value="someone-else"))

    access.provider.run_on_running_instance.assert_not_called()


@pytest.mark.asyncio
async def test_start_uses_native_guest_and_current_instance(access):
    """普通 Cube 安装不包含 aBridge，仍执行固定本地启动。"""
    access.provider.prepare_instance = Mock(return_value=(7, "cube-one"))
    access.provider.run_guest_program.return_value = (0, b'{"status":"ready"}')
    assert (await browser_view.start_browser("owner")).status == "ready"
    access.provider.run_guest_program.assert_called_once_with(
        "owner",
        7,
        user="managed-browser",
        command="/usr/local/bin/python3",
        arguments=["-I", "/opt/yuxi-browser/browser_runtime.py", "start"],
        timeout=67,
        touch_idle=True,
    )


@pytest.mark.asyncio
async def test_view_control_uses_native_ipc_without_device_binding(access):
    """已有 Yuxi 连接仅将当前实例、连接和操作交给 Cube。"""
    access.provider.run_on_running_instance.return_value = (
        0,
        b'{"instance_id":"instance-one","connection_id":"connection-one","mode":"human"}',
    )
    result = await browser_view.control_browser_view("owner", "instance-one", "connection-one", "takeover")
    assert result.mode == "human"
    args, kwargs = access.provider.run_on_running_instance.call_args
    assert args == ("owner", (7, "cube-one"))
    assert kwargs["arguments"] == ["-I", "/opt/yuxi-browser/browser_view.py", "request"]
    assert json.loads(kwargs["stdin_data"]) == {"action": "takeover", "instance_id": "instance-one", "connection_id": "connection-one"}


@pytest.mark.asyncio
async def test_guest_ticket_cannot_inject_websocket_headers(access):
    """私有票据仍是协议输入，换行不能进入出站 Authorization。"""
    payload = {"instance_id": "instance", "connection_id": "connection", "mode": "agent", "token": "secret\r\nInjected: value"}
    access.provider.run_on_running_instance.return_value = (0, json.dumps(payload).encode())
    with pytest.raises(UpstreamError, match="未确认"):
        await browser_view._guest(access.provider, access.identity, "connect")


@pytest.mark.asyncio
async def test_guest_cannot_replace_expected_instance_or_connection(access):
    """即使 guest 返回成功，也不能悄悄切换已有会话。"""
    expected = browser_view.BrowserViewState(instance_id="old", connection_id="connection", mode="agent")
    for changed in ({"instance_id": "new"}, {"connection_id": "new"}):
        access.provider.run_on_running_instance.return_value = (0, json.dumps(expected.model_dump() | changed).encode())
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
