"""真实 PostgreSQL 登录、HTTP 控制和双向 WebSocket 网关的隔离验证。"""

import asyncio
import hashlib
import json
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from psycopg import sql
from sqlalchemy import text, update
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.extensions.devices import devices
from yuxi.modules.sandbox.cube import provider as cube_provider
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.extensions.plugins.abridge import browser_view, managed_browser
from yuxi.modules.extensions.plugins.abridge.browser_enrollment import BrowserBinding
from yuxi.modules.extensions.plugins.abridge.options import AbridgeConnection
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.identity.repositories.login_sessions import LoginSessionRepository
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError, StateConflictError, UpstreamError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]
ORIGIN = "https://yuxi.example"
VIEW = "/api/devices/sandbox-browser/view"
CONTROL = "/api/devices/sandbox-browser/control"


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    """仅替换外部 aBridge/Cube，JWT、登记查询与路由在真实 TCP 和 PG 上执行。"""
    monkeypatch.setenv("YUXI_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("YUXI_CORS_ORIGINS", "")
    monkeypatch.setenv("JWT_SECRET_KEY", "browser-view-fixture-secret-at-least-32-characters")
    monkeypatch.setenv("YUXI_INSTANCE_ID", "browser-view-fixture")
    monkeypatch.setattr(browser_view, "REVALIDATE_SECONDS", 0.8)
    binding = BrowserBinding(
        installation_id=hashlib.sha256(b"cube-owner").hexdigest(),
        revision=4,
        device_id="device-owner",
        status="online",
        key_issued=True,
    )
    grant = {"id": "device-owner", "status": "online", "paused": False, "capabilities": ["browser"]}
    settings = AbridgeConnection("http://bridge.internal", "https://bridge.example", True)
    monkeypatch.setattr(browser_view, "connection_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(browser_view, "read_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(browser_view, "personal_devices", AsyncMock(return_value={"state": "ready", "devices": [grant]}))

    calls = []
    connections = {}
    state = SimpleNamespace(
        instance="instance-one", mode="agent", drained=False, failure=None, wire_headers=[], disconnected=asyncio.Event()
    )
    loop = asyncio.get_running_loop()

    def guest(environment, **kwargs):
        """guest 协议替身独立拒绝过期元组，不由网关决定控制权。"""
        assert environment.sandbox_id == "cube-owner" and environment.envd_token == "fixture"
        kwargs["before_start"]()
        assert kwargs["user"] == "managed-browser" and kwargs["command"] == "/usr/local/bin/python3"
        assert kwargs["arguments"] == ["-I", "/opt/yuxi-managed-browser/browser_view.py", "request"]
        payload = json.loads(kwargs["stdin_data"])
        assert payload["binding"] == {"device_id": "device-owner", "revision": 4, "browser_origin": "https://bridge.example"}
        assert not {"device_id", "revision", "browser_origin"}.intersection(payload)
        action = payload["action"]
        assert kwargs["timeout"] == (45 if action in {"takeover", "release"} else 4)
        calls.append(payload)
        if state.failure == "legacy":
            return 2, b""
        if state.failure == "unavailable":
            return 1, b'{"error":{"code":"viewer_unavailable","message":"guest-private-secret"}}'
        connection = payload.get("connection_id")
        if action == "connect":
            connection = "connection-" + str(len(connections) + 1)
            connections[connection] = state.instance
        elif payload["instance_id"] != state.instance or connections.get(connection) != state.instance:
            return 1, b'{"error":{"code":"stale_instance"}}'
        if action == "takeover":
            state.mode = "requesting"
            state.drained = False
        elif action == "status" and state.mode == "requesting" and state.drained:
            state.mode = "human"
        elif action == "release":
            state.mode = "agent"
        elif action == "disconnect":
            connections.pop(connection)
            loop.call_soon_threadsafe(state.disconnected.set)
        result = {"instance_id": state.instance, "connection_id": connection, "mode": state.mode}
        if action == "connect":
            result["token"] = "guest-private-secret"
        return 0, json.dumps(result).encode()

    upstream_app = FastAPI()

    @upstream_app.websocket("/view")
    async def upstream(websocket: WebSocket):
        """真实私有 WS 只接收服务端票据并回送原始二进制。"""
        headers = dict(websocket.headers)
        state.wire_headers.append(headers)
        assert headers["host"] == "6081-cube-owner.cube.invalid"
        assert headers["authorization"] == "Bearer guest-private-secret"
        assert headers["e2b-traffic-access-token"] == "traffic-private-secret"
        assert not websocket.query_params
        await websocket.accept()
        try:
            await websocket.send_bytes(b"RFB 003.008\n")
            while True:
                await websocket.send_bytes(await websocket.receive_bytes())
        except WebSocketDisconnect:
            return

    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(devices, prefix="/api")
    async with isolated_audit_store(monkeypatch) as (_, sessions):
        async with sessions() as db:
            schema = await db.scalar(text("SELECT current_schema()"))
            department = Department(name="Browser view fixture")
            db.add(department)
            await db.flush()
            owner = User(uid="owner", username="view-owner", department_id=department.id, password_hash="!disabled")
            other = User(uid="other", username="view-other", department_id=department.id, password_hash="!disabled")
            missing_department = User(uid="unassigned", username="view-unassigned", password_hash="!disabled")
            db.add_all([owner, other, missing_department])
            await db.flush()
            end_user = User(
                owner_user_id=owner.id,
                end_user_id="external-user",
                uid="end-user",
                username="view-end-user",
                user_kind="end_user",
                app_id="fixture-app",
                department_id=department.id,
                password_hash="!disabled",
            )
            db.add(end_user)
            await db.flush()
            for scope in ("full", "agents", "knowledge"):
                key = "yxkey_view_" + scope
                db.add(
                    APIKey(
                        key_hash=hashlib.sha256(key.encode()).hexdigest(),
                        key_prefix="yxkey_",
                        name=scope,
                        user_id=owner.id,
                        access_level=scope,
                        app_id="fixture-" + scope,
                        created_by=owner.uid,
                    )
                )
            db.add(
                UserSandbox(
                    uid="owner", generation=7, sandbox_id="cube-owner", state="running", envd_token="fixture", operation_id="fixture"
                )
            )
            await db.commit()
        tokens = {
            user.uid: AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})
            for user in (owner, other, missing_department, end_user)
        }
        repository = SandboxRepository()
        connect_unscoped = repository.connect

        @contextmanager
        def connect_scoped():
            """同步 executor 使用与 HTTP 测试一致的独立 Schema。"""
            with connect_unscoped() as connection:
                connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                yield connection

        monkeypatch.setattr(repository, "connect", connect_scoped)
        async with serve_http(upstream_app) as upstream_http:

            def endpoint(environment):
                """目标只能来自已选实例，虚拟 DNS 不会被用于实际连接。"""
                assert environment.sandbox_id == "cube-owner"
                return {
                    "uri": "ws://6081-cube-owner.cube.invalid/view",
                    "host": "127.0.0.1",
                    "port": upstream_http.base_url.port,
                    "additional_headers": {"e2b-traffic-access-token": "traffic-private-secret"},
                }

            adapter = SimpleNamespace(run_guest_program=guest, browser_view_endpoint=endpoint)
            provider = CubeSandboxProvider(adapter, repository)
            monkeypatch.setattr(browser_view, "get_sandbox_provider", lambda: provider)
            async with serve_http(app) as http:
                yield SimpleNamespace(
                    http=http,
                    url=str(http.base_url).replace("http://", "ws://").rstrip("/") + VIEW,
                    tokens=tokens,
                    sessions=sessions,
                    owner=owner,
                    binding=binding,
                    grant=grant,
                    calls=calls,
                    state=state,
                    provider=provider,
                    repository=repository,
                )


async def test_ws_and_control_share_product_auth_and_do_not_expose_private_endpoints(gateway, caplog):
    """首帧认证后先 ready 再 RFB；控制只作用已有连接，断流不归还 human。"""
    headers = {"Authorization": "Bearer " + gateway.tokens["owner"]}
    body = {"instance_id": "instance-one", "connection_id": "absent", "action": "takeover"}
    before = await gateway.http.post(CONTROL, headers=headers, json=body)
    assert before.status_code == 409 and before.json()["detail"]["code"] == "browser_view_changed"
    assert all(call["action"] != "connect" for call in gateway.calls)

    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
        ready = json.loads(await ws.recv())
        assert ready == {"instance_id": "instance-one", "connection_id": "connection-1", "mode": "agent"}
        assert await ws.recv() == b"RFB 003.008\n"
        await ws.send(b"\x00\xffopaque-rfb\x01")
        assert await ws.recv() == b"\x00\xffopaque-rfb\x01"
        for action, mode, drained in (
            ("takeover", "requesting", False),
            ("status", "requesting", False),
            ("status", "human", True),
            ("release", "agent", True),
            ("takeover", "requesting", False),
            ("status", "human", True),
        ):
            gateway.state.drained = drained
            result = await gateway.http.post(CONTROL, headers=headers, json={**body, **ready, "action": action, "mode": "injected"})
            assert result.status_code == 422
            result = await gateway.http.post(
                CONTROL,
                headers=headers,
                json={"instance_id": ready["instance_id"], "connection_id": ready["connection_id"], "action": action},
            )
            assert result.status_code == 200 and result.json() == {**ready, "mode": mode}
        await asyncio.sleep(0.5)
        assert sum(call["action"] == "heartbeat" for call in gateway.calls) >= 2
    await asyncio.wait_for(gateway.state.disconnected.wait(), 2)
    assert gateway.state.mode == "human"
    assert gateway.calls[-1]["action"] == "disconnect"
    assert gateway.state.wire_headers
    assert "guest-private-secret" not in caplog.text
    assert "traffic-private-secret" not in caplog.text
    assert gateway.tokens["owner"] not in caplog.text


async def test_view_reconnects_and_renews_while_postgres_environment_lock_is_held(gateway, monkeypatch):
    """实际持有用户生命周期锁，握手、帧传输和续租仍应通过。"""
    monkeypatch.setattr(browser_view, "REVALIDATE_SECONDS", 2)
    with gateway.repository.user_lock("owner", wait=False) as connection:
        assert connection is not None
        previous_activity = gateway.repository.environment(connection, "owner")["last_active_at"]
        for _ in range(2):
            async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
                await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
                async with asyncio.timeout(6):
                    ready = json.loads(await ws.recv())
                    assert ready["mode"] == "agent"
                    assert await ws.recv() == b"RFB 003.008\n"
                    await ws.send(b"viewer-traffic-during-operation")
                    assert await ws.recv() == b"viewer-traffic-during-operation"
                    heartbeats = sum(call["action"] == "heartbeat" for call in gateway.calls)
                    while sum(call["action"] == "heartbeat" for call in gateway.calls) == heartbeats:
                        await asyncio.sleep(0.01)
        assert gateway.repository.environment(connection, "owner")["last_active_at"] > previous_activity


async def test_browser_connect_does_not_publish_running_when_cube_stays_paused(gateway, monkeypatch):
    """Cube 接受唤醒后仍未运行时，HTTP 返回可重试错误并保留原实例。"""
    with gateway.repository.connect() as connection:
        connection.execute("UPDATE user_sandboxes SET state='paused' WHERE uid='owner'")
    adapter = gateway.provider.adapter
    monkeypatch.setattr(adapter, "state", lambda _environment: "paused", raising=False)
    monkeypatch.setattr(adapter, "connect", lambda _environment: SimpleNamespace(close=lambda: None), raising=False)
    monkeypatch.setattr(cube_provider, "workspace_mutation", lambda _uid: nullcontext())
    monkeypatch.setattr(managed_browser, "get_sandbox_provider", lambda: gateway.provider)
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(return_value=gateway.binding))
    settings = AbridgeConnection("http://bridge.internal", "https://bridge.example", True)
    monkeypatch.setattr(managed_browser, "_installation_access", AsyncMock(return_value=(settings, "owner")))
    monkeypatch.setattr(managed_browser, "require_browser_client", AsyncMock(side_effect=UpstreamError("来宾未就绪")))

    headers = {"Authorization": "Bearer " + gateway.tokens["owner"]}
    response = await gateway.http.post("/api/devices/sandbox-browser", headers=headers)

    with gateway.repository.connect() as connection:
        row = gateway.repository.environment(connection, "owner")
        assert (row["state"], row["generation"], row["sandbox_id"]) == ("paused", 7, "cube-owner")
    assert response.status_code == 502
    assert response.json()["detail"] == {
        "code": "sandbox_resume_unconfirmed",
        "message": "原运行环境暂时无法恢复，请稍后重试",
    }


@pytest.mark.parametrize("state,generation", [("pausing", 7), ("running", 8)])
async def test_view_success_cannot_touch_a_changed_environment(gateway, monkeypatch, state, generation):
    """来宾已返回成功时，暂停或代次更替也不能发布旧流或刷新新实例。"""
    run = gateway.provider.adapter.run_guest_program
    replacement_activity = utc_now() - timedelta(minutes=1)

    def run_then_change(environment, **kwargs):
        """在真实执行返回与活动更新时间之间发布竞争状态。"""
        result = run(environment, **kwargs)
        with gateway.repository.connect() as connection:
            connection.execute(
                "UPDATE user_sandboxes SET state=%s,generation=%s,last_active_at=%s WHERE uid='owner'",
                (state, generation, replacement_activity),
            )
        return result

    monkeypatch.setattr(gateway.provider.adapter, "run_guest_program", run_then_change)
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
        assert json.loads(await ws.recv())["error"]["code"] == "sandbox_changed"
        with pytest.raises(ConnectionClosed):
            await ws.recv()
    with gateway.repository.connect() as connection:
        row = gateway.repository.environment(connection, "owner")
        assert (row["state"], row["generation"], row["last_active_at"]) == (state, generation, replacement_activity)
    assert gateway.state.wire_headers == []


@pytest.mark.parametrize("failure", ["sandbox_changed", "browser_view_unavailable"])
async def test_view_endpoint_failure_does_not_establish_private_connection(gateway, monkeypatch, failure):
    """真正的端点失败不应重放，或发布虚假的 ready。"""
    attempts = 0

    def unavailable(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        error = UpstreamError if failure == "browser_view_unavailable" else StateConflictError
        raise error("endpoint unavailable", code=failure)

    monkeypatch.setattr(gateway.provider, "browser_view_endpoint", unavailable)
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
        assert json.loads(await ws.recv())["error"]["code"] == failure
        assert attempts == 1 and gateway.state.wire_headers == []
        with pytest.raises(ConnectionClosed):
            await ws.recv()


@pytest.mark.parametrize("credential", ["full", "agents", "knowledge", "bad-jwt", "unassigned", "end-user"])
async def test_ws_rejects_api_keys_invalid_jwt_and_non_product_identities(gateway, credential):
    """完整 Key 也不能进入网关，JWT 仍执行部门与终端用户边界。"""
    token = gateway.tokens.get(credential, "yxkey_view_" + credential if credential != "bad-jwt" else "bad-jwt")
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": token}))
        with pytest.raises(ConnectionClosed) as closed:
            await ws.recv()
        assert closed.value.rcvd.code == 1008
    assert gateway.calls == []
    result = await gateway.http.post(
        CONTROL, headers={"Authorization": "Bearer " + token}, json={"instance_id": "i", "connection_id": "c", "action": "status"}
    )
    assert result.status_code in {400, 401, 403}
    assert gateway.calls == []


@pytest.mark.parametrize(
    "origin,query", [(None, ""), ("https://attacker.example", ""), ("null", ""), (ORIGIN, "?uid=other"), (ORIGIN, "?token=not-accepted")]
)
async def test_origin_and_query_rejected_before_accept_even_with_forged_host(gateway, origin, query):
    """请求 Host 不拥有来源信任，URL 不接受凭据或目标字段。"""
    with pytest.raises(InvalidStatus) as error:
        async with connect(gateway.url + query, origin=origin, additional_headers={"X-Forwarded-Host": "attacker.example"}, proxy=None):
            pytest.fail("unexpected accept")
    assert error.value.response.status_code == 403
    assert gateway.calls == []


@pytest.mark.parametrize("target", [{"uid": "other"}, {"host": "169.254.169.254"}, {"port": 22}, {"device_id": "other"}])
async def test_malicious_target_fields_never_reach_guest(gateway, target):
    """两种产品入口都拒绝客户端挑选用户、设备或网络目的地。"""
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["owner"], **target}))
        with pytest.raises(ConnectionClosed) as closed:
            await ws.recv()
        assert closed.value.rcvd.code == 1008
    response = await gateway.http.post(
        CONTROL,
        headers={"Authorization": "Bearer " + gateway.tokens["owner"]},
        json={"instance_id": "i", "connection_id": "c", "action": "status", **target},
    )
    assert response.status_code == 422 and gateway.calls == []


@pytest.mark.parametrize(
    "change", ["jwt", "deleted", "grant", "capability", "binding", "generation", "guest_instance", "unavailable", "timeout"]
)
async def test_stream_fails_closed_on_revocation_or_identity_change(gateway, monkeypatch, change):
    """既有流在授权窗口内终止，且不会继续发送已撤销的 RFB 字节。"""
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
        ready = json.loads(await ws.recv())
        assert ready["mode"] == "agent"
        assert await ws.recv() == b"RFB 003.008\n"
        if change == "jwt":
            async with gateway.sessions() as db:
                await LoginSessionRepository(db).revoke_token(gateway.tokens["owner"], utc_now() + timedelta(minutes=10))
                await db.commit()
        elif change == "deleted":
            async with gateway.sessions() as db:
                await db.execute(update(User).where(User.id == gateway.owner.id).values(is_deleted=1))
                await db.commit()
        elif change == "grant":
            gateway.grant["id"] = "different"
        elif change == "capability":
            gateway.grant["capabilities"] = []
        elif change == "binding":
            gateway.binding.revision += 1
        elif change == "generation":
            async with gateway.sessions() as db:
                await db.execute(update(UserSandbox).where(UserSandbox.uid == "owner").values(generation=8))
                await db.commit()
        elif change == "guest_instance":
            gateway.state.instance = "restarted"
        elif change == "timeout":
            monkeypatch.setattr(browser_view, "AUTHORIZE_SECONDS", 0.8)
            monkeypatch.setattr(browser_view, "GRANT_RECHECK_EVERY", 1)

            async def hung_grant(uid):
                """上游无响应也不能无限使用已过期的授权窗口。"""
                await asyncio.Future()

            monkeypatch.setattr(browser_view, "personal_devices", hung_grant)
        else:
            gateway.state.failure = change
        async with asyncio.timeout(2):
            with pytest.raises(ConnectionClosed) as closed:
                await ws.recv()
            assert closed.value.rcvd.code in {1008, 1011}


async def test_forged_host_cannot_authorize_attacker_origin(gateway):
    """即使 Origin 等于伪造 Host，部署来源白名单仍拒绝握手。"""
    with pytest.raises(InvalidStatus) as error:
        async with connect(
            "ws://attacker.example" + VIEW,
            origin="http://attacker.example",
            host="127.0.0.1",
            port=gateway.http.base_url.port,
            proxy=None,
        ):
            pytest.fail("unexpected accept")
    assert error.value.response.status_code == 403 and gateway.calls == []


async def test_old_template_ws_reports_upgrade_before_ready(gateway):
    """旧模板不会退回其他通道，也不会发出虚假的 ready。"""
    gateway.state.failure = "legacy"
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
        assert json.loads(await ws.recv()) == {
            "error": {"status": 409, "code": "browser_view_upgrade_required", "message": "运行环境需要升级浏览器查看组件"}
        }
        with pytest.raises(ConnectionClosed):
            await ws.recv()
    assert gateway.state.wire_headers == []


async def test_control_reauthorizes_and_maps_stale_and_legacy_guest_errors(gateway):
    """控制入口没有创建会话的权力，也不能跨用户使用已知连接身份。"""
    body = {"instance_id": "stale", "connection_id": "absent", "action": "status"}
    headers = {"Authorization": "Bearer " + gateway.tokens["owner"]}
    assert (await gateway.http.post(CONTROL, json=body)).status_code == 401
    for action in ("connect", "heartbeat", "disconnect"):
        assert (await gateway.http.post(CONTROL, headers=headers, json=body | {"action": action})).status_code == 422
    other = await gateway.http.post(CONTROL, headers={"Authorization": "Bearer " + gateway.tokens["other"]}, json=body)
    assert other.status_code == 409 and gateway.calls == []
    for failure, status, message in (
        (None, 409, "已失效"),
        ("legacy", 409, "运行环境需要升级浏览器查看组件"),
        ("unavailable", 503, "未确认"),
    ):
        gateway.state.failure = failure
        result = await gateway.http.post(CONTROL, headers=headers, json=body)
        assert result.status_code == status and message in result.json()["detail"]["message"]
        assert "guest-private-secret" not in result.text
    gateway.grant["capabilities"] = []
    before = len(gateway.calls)
    assert (await gateway.http.post(CONTROL, headers=headers, json=body | {"action": "takeover"})).status_code == 403
    assert len(gateway.calls) == before


async def test_first_frame_deadline_and_binary_budget(gateway, monkeypatch):
    """首帧五秒内未认证会关闭，认证后拒绝文本和超预算帧。"""
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        async with asyncio.timeout(6):
            with pytest.raises(ConnectionClosed) as closed:
                await ws.recv()
        assert closed.value.rcvd.code == 1008
    assert gateway.calls == []
    monkeypatch.setattr(browser_view, "MAX_FRAME_BYTES", 32)
    for data in ("not-rfb", b"x" * 33):
        async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
            await ws.send(json.dumps({"token": gateway.tokens["owner"]}))
            assert json.loads(await ws.recv())["mode"] == "agent"
            assert await ws.recv() == b"RFB 003.008\n"
            await ws.send(data)
            async with asyncio.timeout(2):
                try:
                    response = await ws.recv()
                    assert json.loads(response)["error"]["status"] == 409
                    await ws.recv()
                except ConnectionClosed as closed:
                    assert closed.rcvd.code == 1008
