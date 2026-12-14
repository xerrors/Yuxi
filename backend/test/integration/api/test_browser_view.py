"""真实 PostgreSQL 登录、HTTP 控制和双向 WebSocket 网关的隔离验证。"""

import asyncio
import hashlib
import json
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from langchain_core.tools import ToolException
from psycopg import sql
from sqlalchemy import select, text, update
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.extensions.devices import devices
from yuxi.api.routers.public_v1.agents import public_agents_router
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.definitions import DEFAULT_SHARE_CONFIG
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services import browser_takeover as takeover
from yuxi.modules.agents.services import checkpoint_state
from yuxi.modules.agents.services import sandbox_browser as browser_view
from yuxi.modules.agents.services.checkpoint_state import build_agent_state_projection, get_agent_state_view
from yuxi.modules.agents.services.public_resources import public_waitpoint
from yuxi.modules.extensions.plugins.abridge import managed_browser
from yuxi.modules.sandbox.cube import provider as cube_provider
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.extensions.plugins.abridge.takeover_tool import request_browser_takeover
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.identity.repositories.login_sessions import LoginSessionRepository
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError, StateConflictError, UpstreamError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]
ORIGIN = "https://yuxi.example"
VIEW = "/api/devices/cube-browser/view"
CONTROL = "/api/devices/cube-browser/control"


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    """仅替换外部 aBridge/Cube，JWT、登记查询与路由在真实 TCP 和 PG 上执行。"""
    monkeypatch.setenv("YUXI_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("YUXI_CORS_ORIGINS", "")
    monkeypatch.setenv("JWT_SECRET_KEY", "browser-view-fixture-secret-at-least-32-characters")
    monkeypatch.setenv("YUXI_INSTANCE_ID", "browser-view-fixture")
    monkeypatch.setattr(browser_view, "REVALIDATE_SECONDS", 0.8)
    # 任何触达 aBridge 都会让此测试失败，包括外部 APP 接管。
    monkeypatch.setattr(managed_browser, "connection_settings", AsyncMock(side_effect=AssertionError("aBridge must be optional")))
    monkeypatch.setattr(managed_browser, "read_binding", AsyncMock(side_effect=AssertionError("aBridge must be optional")))
    calls = []
    connections = {}
    state = SimpleNamespace(instance="instance-one", mode="agent", failure=None, wire_headers=[], disconnected=asyncio.Event())
    loop = asyncio.get_running_loop()

    def guest(environment, **kwargs):
        """guest 协议替身独立拒绝过期元组，不由网关决定控制权。"""
        assert environment.sandbox_id == "cube-owner" and environment.envd_token == "fixture"
        kwargs["before_start"]()
        assert kwargs["user"] == "managed-browser" and kwargs["command"] == "/usr/local/bin/python3"
        if kwargs["arguments"][1] == "/opt/yuxi-browser/browser_runtime.py":
            action = kwargs["arguments"][-1]
            assert action in {"start", "status"}
            calls.append({"action": action})
            return 0, b'{"status":"ready"}'
        assert kwargs["arguments"] == ["-I", "/opt/yuxi-browser/browser_view.py", "request"]
        payload = json.loads(kwargs["stdin_data"])
        action = payload["action"]
        assert set(payload) == ({"action"} if action == "connect" else {"action", "instance_id", "connection_id"})
        assert kwargs["timeout"] == 4
        calls.append(payload)
        if state.failure == "legacy":
            return 2, b""
        if state.failure == "unavailable":
            return 1, b'{"status":"failed","error":{"code":"viewer_unavailable","message":"guest-private-secret"}}'
        connection = payload.get("connection_id")
        if action == "connect":
            connection = "connection-" + str(len(connections) + 1)
            connections[connection] = state.instance
            state.mode = "agent"
        elif payload["instance_id"] != state.instance or connections.get(connection) != state.instance:
            return 1, b'{"status":"failed","error":{"code":"stale_instance"}}'
        if action == "takeover":
            state.mode = "human"
        elif action == "release":
            state.mode = "agent"
            if getattr(state, "drop_release_reply", False):
                raise RuntimeError("fixture dropped the response after release")
        elif action == "disconnect":
            connections.pop(connection)
            state.mode = "agent"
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
    app.include_router(public_agents_router, prefix="/api")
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

            adapter = SimpleNamespace(run_guest_program=guest, browser_view_endpoint=endpoint, state=lambda _: "running")
            provider = CubeSandboxProvider(adapter, repository)
            monkeypatch.setattr(browser_view, "get_sandbox_provider", lambda: provider)
            async with serve_http(app) as http:
                yield SimpleNamespace(
                    http=http,
                    schema=schema,
                    url=str(http.base_url).replace("http://", "ws://").rstrip("/") + VIEW,
                    tokens=tokens,
                    sessions=sessions,
                    owner=owner,
                    calls=calls,
                    state=state,
                    provider=provider,
                    repository=repository,
                )


async def test_product_takeover_requires_started_browser_instead_of_window_link(gateway):
    """产品会话不再返回无凭据页面链接；浏览器未就绪时直接拒绝。"""
    runtime = SimpleNamespace(context=SimpleNamespace(actor_scope=ActorScope(uid="other", app_id=None), thread_id="thread-one"))
    with pytest.raises(ToolException, match="请先连接本人的沙盒浏览器"):
        await request_browser_takeover.coroutine(reason="请登录淘宝", runtime=runtime)
    assert gateway.calls == []


@pytest.mark.parametrize(
    "scope",
    [None, ActorScope(uid="owner", app_id="fixture-app"), ActorScope(uid="owner", app_id=None, api_key_id=1)],
)
async def test_takeover_rejects_missing_or_partial_actor_before_browser_access(gateway, scope):
    runtime = SimpleNamespace(context=SimpleNamespace(actor_scope=scope, thread_id="thread-one"))
    with pytest.raises(ToolException, match="已认证的用户|有效的 APP 身份|原个人 API Key 不可用"):
        await request_browser_takeover.coroutine(reason="请登录", runtime=runtime)
    assert gateway.calls == []


async def test_viewer_without_sandbox_grants_no_access_to_other_browser(gateway):
    """没有沙盒的用户即使持有本人登录态也不能观看别人的浏览器。"""
    async with connect(gateway.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": gateway.tokens["other"]}))
        error = json.loads(await ws.recv())
        assert error["error"]["code"] == "browser_view_not_ready"
    assert gateway.calls == []


async def test_native_browser_start_works_with_abridge_unavailable(gateway):
    """个人入口从本地 Cube 启动 Chromium，不依赖设备登记或 aBridge 登录。"""
    headers = {"Authorization": "Bearer " + gateway.tokens["owner"]}
    response = await gateway.http.post("/api/devices/cube-browser", headers=headers)
    assert response.status_code == 200 and response.json() == {"status": "ready"}, response.text
    response = await gateway.http.get("/api/devices/cube-browser", headers=headers)
    assert response.status_code == 200 and response.json() == {"status": "ready"}, response.text
    assert gateway.calls == [{"action": "start"}, {"action": "status"}]


async def test_ws_and_control_share_product_auth_and_do_not_expose_private_endpoints(gateway, caplog):
    """首帧认证后先 ready 再 RFB；控制只作用已有连接，断流撤销键鼠。"""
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
        for action, mode in (("takeover", "human"), ("status", "human"), ("release", "agent"), ("takeover", "human")):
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
    assert gateway.state.mode == "agent"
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
    headers = {"Authorization": "Bearer " + gateway.tokens["owner"]}
    response = await gateway.http.post("/api/devices/cube-browser", headers=headers)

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
        if kwargs["arguments"][-1] != "request":
            return result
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


@pytest.mark.parametrize("change", ["jwt", "deleted", "generation", "guest_instance", "unavailable"])
async def test_stream_fails_closed_on_revocation_or_identity_change(gateway, change):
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
        elif change == "generation":
            async with gateway.sessions() as db:
                await db.execute(update(UserSandbox).where(UserSandbox.uid == "owner").values(generation=8))
                await db.commit()
        elif change == "guest_instance":
            gateway.state.instance = "restarted"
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


@pytest_asyncio.fixture
async def app_takeover(gateway, monkeypatch, tmp_path, request):
    """以真实产品登录、个人或 APP Key、现有网关和 PG 发布接管入口。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    mode = getattr(request, "param", "app")
    product = mode == "product"
    personal = mode == "personal"
    app_id = None if personal or product else "fixture-app"
    uid = "owner" if personal or product else "end-user"
    (user_workspace_dir(uid) / "projects/takeover").mkdir(parents=True)
    key = "yxkey_browser_takeover_fixture"
    thread_id = "app-takeover-thread"
    turn_id = "app-takeover-turn"
    run_id = "app-takeover-run"
    async with gateway.sessions() as db:
        app_key = APIKey(
            key_hash=hashlib.sha256(key.encode()).hexdigest(),
            key_prefix="yxkey_",
            name="takeover",
            user_id=gateway.owner.id,
            access_level="agents",
            app_id=app_id,
            created_by=gateway.owner.uid,
        )
        if not personal and not product:
            db.add(UserSandbox(uid=uid, generation=7, sandbox_id="cube-owner", state="running", envd_token="fixture", operation_id="app"))
        db.add_all(
            [
                app_key,
                Agent(
                    slug="takeover-agent",
                    backend_id="ChatbotAgent",
                    name="Takeover fixture",
                    created_by=gateway.owner.uid,
                    share_config=DEFAULT_SHARE_CONFIG.copy(),
                    visibility="shared",
                ),
                Project(
                    id="takeover-project", uid=uid, selection_status="implicit", directory_mode="managed", workdir_path="projects/takeover"
                ),
            ]
        )
        await db.flush()
        session = Session(
            thread_id=thread_id,
            uid=uid,
            app_id=app_id,
            agent_id="takeover-agent",
            project_id="takeover-project",
            config_snapshot={"model": "test:chat", "tool_approval_mode": "default"},
        )
        db.add(session)
        await db.flush()
        turn = AgentTurn(id=turn_id, thread_id=thread_id, uid=uid, app_id=app_id, status="running", current_run_id=run_id)
        run = AgentRun(
            id=run_id,
            thread_id=thread_id,
            runtime_scope_id=thread_id,
            agent_slug="takeover-agent",
            uid=uid,
            app_id=app_id,
            api_key_id=None if product else app_key.id,
            turn_id=turn_id,
            session_record_id=session.id,
            input_payload={},
            status="running",
            run_type="chat",
        )
        db.add(turn)
        await db.flush()
        db.add(run)
        await db.commit()
        scope = ActorScope(uid=uid, app_id=app_id, api_key_id=None if product else app_key.id)

    runtime = SimpleNamespace(context=SimpleNamespace(actor_scope=scope, thread_id=thread_id, run_id=run_id))
    link = await request_browser_takeover.coroutine(reason="请登录测试页面", runtime=runtime)
    async with gateway.sessions() as db:
        waitpoint = (await db.get(AgentTurn, turn_id)).waitpoint
    yield SimpleNamespace(
        gateway=gateway,
        thread_id=thread_id,
        link=link,
        waitpoint=waitpoint,
        turn_id=turn_id,
        run_id=run_id,
        app_key_id=None if product else scope.api_key_id,
        scope=scope,
        headers=(
            {"Authorization": "Bearer " + gateway.tokens[uid]}
            if product
            else {"Authorization": "Bearer " + key, **({} if personal else {"X-End-User-Id": "external-user"})}
        ),
        public=f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}",
        viewer=f"/api/devices/browser-takeover/{turn_id}/{waitpoint['id']}",
    )


@pytest.mark.parametrize("app_takeover", ["app", "personal"], indirect=True)
@pytest.mark.parametrize("failure", ["none", "release-reply"])
async def test_app_takeover_authorizes_redeems_once_and_keeps_turn_running(app_takeover, monkeypatch, failure):
    """真实 HTTP 与 PG 上核对同一身份、兑换并发、二进制画面和交还后不恢复原轮次。"""
    app = app_takeover
    http = app.gateway.http
    snapshot = await http.get(app.public, headers=app.headers)
    assert snapshot.status_code == 200, snapshot.text
    waitpoint = snapshot.json()["yuxi"]["waitpoint"]
    assert waitpoint["kind"] == "browser_takeover" and waitpoint["run_id"] == app.run_id
    assert waitpoint["reason"] == "请登录测试页面" and "browser" not in waitpoint
    assert urlsplit(waitpoint["url"]).fragment.startswith("ticket=")
    assert snapshot.headers["cache-control"] == "no-store"
    authorize_url = app.public + "/browser-takeover/authorize"
    request = {"waitpoint_id": waitpoint["id"]}
    if app.scope.app_id:
        denied = await http.post(authorize_url, json=request, headers={**app.headers, "X-End-User-Id": "different-user"})
        assert denied.status_code == 404
        without_end_user = await http.post(authorize_url, json=request, headers={"Authorization": app.headers["Authorization"]})
        assert without_end_user.status_code == 403
    authorized = await http.post(authorize_url, json=request, headers=app.headers)
    assert authorized.status_code == 200, authorized.text
    assert authorized.headers["cache-control"] == "no-store"
    assert authorized.json()["url"] == waitpoint["url"]
    ticket = urlsplit(waitpoint["url"]).fragment.removeprefix("ticket=")
    wrong_ticket = await http.post(app.viewer + "/redeem", json={"ticket": "0" * 64, "viewer_token": "9" * 64})
    assert wrong_ticket.status_code == 403

    async def redeem(token):
        """兑换响应由真实数据库事务决定。"""
        return await http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": token})

    tokens = ["1" * 64, "2" * 64]
    # 两个 HTTP 请求都先读到 requested，再争用实际事务锁。
    barrier = asyncio.Barrier(2)
    original_lock = AgentTurnRepository.acquire_browser_takeover_user_lock

    async def synchronize(repo, uid):
        """固定需要在锁里刷新 Turn 的竞态顺序。"""
        async with asyncio.timeout(3):
            await barrier.wait()
        await original_lock(repo, uid)

    with monkeypatch.context() as race:
        race.setattr(AgentTurnRepository, "acquire_browser_takeover_user_lock", synchronize)
        responses = await asyncio.gather(*(redeem(token) for token in tokens))
    assert sorted(response.status_code for response in responses) == [204, 409]
    token = tokens[next(index for index, response in enumerate(responses) if response.status_code == 204)]
    assert (await redeem(token)).status_code == 204
    assert (await http.post(authorize_url, json=request, headers=app.headers)).status_code == 409
    redeemed_snapshot = await http.get(app.public, headers=app.headers)
    assert redeemed_snapshot.status_code == 200
    assert not urlsplit(redeemed_snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment
    auth = {"Authorization": "Bearer " + token}
    premature_complete = await http.post(app.viewer + "/complete", headers=auth)
    assert premature_complete.status_code == 409 and premature_complete.json()["detail"]["code"] == "browser_takeover_not_returned"

    url = str(http.base_url).replace("http://", "ws://").rstrip("/") + app.viewer + "/view"
    async with connect(url, origin=ORIGIN) as websocket:
        await websocket.send(json.dumps({"token": token}))
        ready = json.loads(await websocket.recv())
        assert ready["mode"] == "agent" and "token" not in ready
        assert await websocket.recv() == b"RFB 003.008\n"
        body = {key: ready[key] for key in ("instance_id", "connection_id")}

        async def control(action, data=body):
            """通过产品接管端点操作当前 WebSocket。"""
            return await http.post(app.viewer + "/control", json={**data, "action": action}, headers={"Authorization": "Bearer " + token})

        stale = await control("takeover", {**body, "connection_id": "stale"})
        assert stale.status_code == 409
        premature = await control("release")
        assert premature.status_code == 409
        taken = await control("takeover")
        assert taken.status_code == 200 and taken.json()["mode"] == "human", taken.text
        assert (await control("status")).json()["mode"] == "human"
        original_guest = app.gateway.provider.adapter.run_guest_program

        def observe_release(environment, **kwargs):
            """来宾收到交还前，独立 PG 连接必须看到已提交意图且用户锁仍在。"""
            if kwargs["arguments"][-1] == "request" and json.loads(kwargs["stdin_data"])["action"] == "release":
                with app.gateway.repository.connect() as connection:
                    row = connection.execute("SELECT waitpoint FROM agent_turns WHERE id=%s", (app.turn_id,)).fetchone()
                    assert row["waitpoint"]["browser"]["phase"] == "returning"
                    lock = connection.execute(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired",
                        (f"browser-takeover:{app.scope.uid}",),
                    ).fetchone()
                    assert lock["acquired"] is False
            return original_guest(environment, **kwargs)

        monkeypatch.setattr(app.gateway.provider.adapter, "run_guest_program", observe_release)
        app.gateway.state.drop_release_reply = failure == "release-reply"
        released = await control("release")
        if failure != "none":
            assert released.status_code == 503 and app.gateway.state.mode == "agent"
        else:
            assert released.status_code == 200 and released.json()["mode"] == "agent", released.text

    # 来宾已交还而回执丢失时，重连确认 agent 状态，再消费等待点。
    if failure == "release-reply":
        assert (await http.post(app.viewer + "/complete", headers=auth)).status_code == 409
        async with connect(url, origin=ORIGIN) as websocket:
            await websocket.send(json.dumps({"token": token}))
            assert json.loads(await websocket.recv())["mode"] == "agent"
    # 交还只释放浏览器控制权；任务由用户在会话里回复后继续，不产生恢复执行。
    assert (await http.post(app.viewer + "/complete", headers=auth)).status_code == 204
    assert (await http.post(app.viewer + "/complete", headers=auth)).status_code == 204
    async with app.gateway.sessions() as db:
        turn = await db.get(AgentTurn, app.turn_id)
        assert turn.status == "running" and turn.current_run_id == app.run_id
        assert turn.waitpoint["browser"]["phase"] == "returned"
        assert await db.scalar(select(AgentRun.id).where(AgentRun.resume_from_run_id == app.run_id)) is None


@pytest.mark.parametrize("app_takeover", ["product"], indirect=True)
async def test_product_takeover_uses_same_ticket_link_and_keeps_turn(app_takeover):
    """产品登录身份与 API Key 走同一入口：认证边界交付票据，交还后不恢复原轮次。"""
    app = app_takeover
    http = app.gateway.http
    snapshot = await http.get(app.public, headers=app.headers)
    assert snapshot.status_code == 200, snapshot.text
    waitpoint = snapshot.json()["yuxi"]["waitpoint"]
    assert waitpoint["kind"] == "browser_takeover" and "browser" not in waitpoint
    ticket = urlsplit(waitpoint["url"]).fragment.removeprefix("ticket=")
    assert len(ticket) == 64

    token = "7" * 64
    assert (await http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": token})).status_code == 204

    url = str(http.base_url).replace("http://", "ws://").rstrip("/") + app.viewer + "/view"
    async with connect(url, origin=ORIGIN) as websocket:
        await websocket.send(json.dumps({"token": token}))
        ready = json.loads(await websocket.recv())
        body = {key: ready[key] for key in ("instance_id", "connection_id")}

        async def control(action):
            """通过接管端点操作当前观看连接。"""
            return await http.post(
                app.viewer + "/control", json={**body, "action": action}, headers={"Authorization": "Bearer " + token}
            )

        assert (await control("takeover")).json()["mode"] == "human"
        released = await control("release")
        assert released.status_code == 200 and released.json()["mode"] == "agent", released.text

    async with app.gateway.sessions() as db:
        turn = await db.get(AgentTurn, app.turn_id)
        assert turn.status == "running" and turn.waitpoint["browser"]["phase"] == "returned"
        assert await db.scalar(select(AgentRun.id).where(AgentRun.resume_from_run_id == app.run_id)) is None


async def test_takeover_public_projections_exclude_private_and_unknown_fields(app_takeover, monkeypatch):
    """真实 PG 保存私有等待点；公开等待点、持久面板及旧缓存读取均按白名单。"""
    app = app_takeover
    thread_id = app.thread_id
    private_fields = {
        "browser": app.waitpoint["browser"],
        "viewer_hash": "private-viewer-digest",
        "api_key_id": app.app_key_id,
        "binding": app.waitpoint["browser"]["binding"],
        "future_private": {"secret": "must-not-be-public"},
    }
    interrupt = {
        "kind": "browser_takeover",
        "reason": "请登录测试页面",
        "thread_id": thread_id,
        "status": "browser_takeover_required",
        **private_fields,
    }
    projection = build_agent_state_projection({}, interrupt, checkpoint_id="checkpoint-fixture", run_id=app.run_id)
    expected_interrupt = {
        "kind": "browser_takeover",
        "reason": "请登录测试页面",
        "thread_id": thread_id,
        "status": "browser_takeover_required",
    }
    async with app.gateway.sessions() as db:
        turn = await db.get(AgentTurn, app.turn_id)
        turn.waitpoint = {**turn.waitpoint, **private_fields}
        session = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        session.agent_state_view = projection
        await db.commit()

    async with app.gateway.sessions() as db:
        session = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        assert session.agent_state_view["interrupt"] == expected_interrupt
        # 已持久化的旧面板即使含未知私有字段，读取时也必须再次投影。
        session.agent_state_view = {**session.agent_state_view, "interrupt": interrupt}
        await db.commit()

    async def cached_checkpoint(*_args, **_kwargs):
        """隔离 checkpoint oracle，只证明缓存过滤，不修改生产授权。"""
        return "checkpoint-fixture"

    # 面板缓存只在 interrupted Run 与 waiting Turn 上给出中断；本例临时对齐后恢复，后续真实 HTTP 仍按运行轮次执行。
    monkeypatch.setattr(checkpoint_state, "get_latest_root_checkpoint_id", cached_checkpoint)
    async with app.gateway.sessions() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == app.run_id).values(status="interrupted"))
        await db.execute(update(AgentTurn).where(AgentTurn.id == app.turn_id).values(status="waiting"))
        await db.commit()
    async with app.gateway.sessions() as db:
        user = await db.scalar(select(User).where(User.uid == "end-user"))
        view = await get_agent_state_view(thread_id=thread_id, current_user=user, db=db, app_id="fixture-app", include_relations=False)
        assert view["interrupt"] == {**expected_interrupt, "run_id": app.run_id}
    async with app.gateway.sessions() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == app.run_id).values(status="running"))
        await db.execute(update(AgentTurn).where(AgentTurn.id == app.turn_id).values(status="running"))
        await db.commit()

    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    assert snapshot.status_code == 200, snapshot.text
    authorized = snapshot.json()["yuxi"]["waitpoint"]
    assert urlsplit(authorized["url"]).fragment.startswith("ticket=")
    expected = {
        "id": app.waitpoint["id"],
        "run_id": app.run_id,
        "kind": "browser_takeover",
        "reason": "请登录测试页面",
        "url": app.waitpoint["url"],
        "expires_at": app.waitpoint["expires_at"],
    }
    assert {**authorized, "url": app.waitpoint["url"]} == expected
    async with app.gateway.sessions() as db:
        persisted = (await db.get(AgentTurn, app.turn_id)).waitpoint
        assert public_waitpoint(persisted) == expected
        assert "ticket=" not in json.dumps(persisted)
        assert "ticket=" not in json.dumps((await db.scalar(select(Session).where(Session.thread_id == thread_id))).agent_state_view)


@pytest.mark.parametrize("app_takeover", ["app", "personal"], indirect=True)
async def test_takeover_delivers_ticket_only_at_authenticated_boundary(app_takeover):
    """票据只在认证边界交付；其他终端、JWT 和持久状态都拿不到。"""
    app = app_takeover
    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    assert snapshot.status_code == 200, snapshot.text
    ticket = urlsplit(snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment.removeprefix("ticket=")
    assert len(ticket) == 64
    if app.scope.app_id:
        other = await app.gateway.http.get(app.public, headers={**app.headers, "X-End-User-Id": "other-terminal"})
        assert other.status_code == 404 and "ticket=" not in other.text
    else:
        jwt_headers = {"Authorization": "Bearer " + app.gateway.tokens["owner"]}
        jwt = await app.gateway.http.get(app.public, headers=jwt_headers)
        assert jwt.status_code == 200 and "ticket=" not in jwt.text
        denied = await app.gateway.http.post(
            app.public + "/browser-takeover/authorize", headers=jwt_headers, json={"waitpoint_id": app.waitpoint["id"]}
        )
        assert denied.status_code == 403
    async with app.gateway.sessions() as db:
        assert "ticket=" not in json.dumps((await db.get(AgentTurn, app.turn_id)).waitpoint)
    redeemed = await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": "4" * 64})
    assert redeemed.status_code == 204


@pytest.mark.parametrize("app_takeover", ["app", "personal"], indirect=True)
async def test_takeover_rejects_other_key_and_revoked_original_key(app_takeover):
    """同用户同 APP 的新 Key 也不能取得旧任务票据；已兑换会话随原 Key 撤销。"""
    app = app_takeover
    key = "yxkey_browser_other_fixture"
    async with app.gateway.sessions() as db:
        db.add(
            APIKey(
                key_hash=hashlib.sha256(key.encode()).hexdigest(),
                key_prefix="yxkey_",
                name="other",
                user_id=app.gateway.owner.id,
                access_level="agents",
                app_id=app.scope.app_id,
                created_by="owner",
            )
        )
        await db.commit()
    other_headers = {**app.headers, "Authorization": "Bearer " + key}
    wrong = await app.gateway.http.get(app.public, headers=other_headers)
    assert wrong.status_code == 200, wrong.text
    assert not urlsplit(wrong.json()["yuxi"]["waitpoint"]["url"]).fragment and "ticket=" not in wrong.text
    other_authorize = await app.gateway.http.post(
        app.public + "/browser-takeover/authorize", headers=other_headers, json={"waitpoint_id": app.waitpoint["id"]}
    )
    assert other_authorize.status_code == 403 and "原身份" in other_authorize.text
    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    ticket = urlsplit(snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment.removeprefix("ticket=")
    token = "5" * 64
    assert (await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": token})).status_code == 204
    async with app.gateway.sessions() as db:
        await db.execute(update(APIKey).where(APIKey.id == app.app_key_id).values(revoked_at=utc_now()))
        await db.commit()
    retry = await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": token})
    assert retry.status_code == 403
    control = await app.gateway.http.post(
        app.viewer + "/control",
        headers={"Authorization": "Bearer " + token},
        json={"instance_id": "instance-one", "connection_id": "connection-1", "action": "status"},
    )
    assert control.status_code == 403
    denied = await app.gateway.http.get(app.public, headers=app.headers)
    assert denied.status_code in {401, 403} and "ticket=" not in denied.text


@pytest.mark.parametrize("app_takeover", ["personal"], indirect=True)
@pytest.mark.parametrize("change", ["locked", "deleted", "knowledge", "foreign_owner", "app_key", "expired_key"])
async def test_personal_takeover_revalidates_saved_identity_before_redeem(app_takeover, change):
    """已交付票据不能绕过人类用户状态、Key 所属及当前 Agents 权限。"""
    app = app_takeover
    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    ticket = urlsplit(snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment.removeprefix("ticket=")
    async with app.gateway.sessions() as db:
        if change == "locked":
            await db.execute(update(User).where(User.uid == "owner").values(login_locked_until=utc_now() + timedelta(minutes=5)))
        elif change == "deleted":
            await db.execute(update(User).where(User.uid == "owner").values(is_deleted=1))
        else:
            key = await db.get(APIKey, app.app_key_id)
            if change == "knowledge":
                key.access_level = "knowledge"
            elif change == "foreign_owner":
                key.user_id = await db.scalar(select(User.id).where(User.uid == "other"))
            elif change == "app_key":
                key.app_id = "fixture-app"
            else:
                key.expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()
    denied = await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": "6" * 64})
    assert denied.status_code == 403
    message = "所属用户不可用" if change in {"locked", "deleted"} else "原个人 API Key 不可用"
    assert message in denied.text
    async with app.gateway.sessions() as db:
        assert (await db.get(AgentTurn, app.turn_id)).waitpoint["browser"]["phase"] == "requested"


async def test_app_takeover_link_expires_five_minutes_after_publication(app_takeover, monkeypatch):
    """正确 APP 的未兑换票据在五分钟边界被拒绝，原任务仍等待。"""
    app = app_takeover
    authorize_url = app.public + "/browser-takeover/authorize"
    request = {"waitpoint_id": app.waitpoint["id"]}
    deadline = app.waitpoint["expires_at"]
    monkeypatch.setattr(takeover, "_now", lambda: deadline - 1)
    authorized = await app.gateway.http.post(authorize_url, json=request, headers=app.headers)
    assert authorized.status_code == 200 and authorized.json()["expires_at"] == deadline
    ticket = urlsplit(authorized.json()["url"]).fragment.removeprefix("ticket=")
    monkeypatch.setattr(takeover, "_now", lambda: deadline)
    result = await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": "3" * 64})
    assert result.status_code == 409 and result.json()["detail"]["code"] == "browser_takeover_expired"
    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    assert snapshot.status_code == 200
    assert not urlsplit(snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment
    async with app.gateway.sessions() as db:
        turn = await db.get(AgentTurn, app.turn_id)
        assert turn.status == "running" and turn.waitpoint["browser"]["phase"] == "requested"
        assert await db.scalar(select(AgentRun.id).where(AgentRun.resume_from_run_id == app.run_id)) is None


@pytest.mark.parametrize("previous", ["returned", "expired"])
async def test_republish_takeover_never_reactivates_previous_ticket(app_takeover, monkeypatch, previous):
    """同一 Run 重试保留有效链接，交还或过期后重新申请不得复活旧票据。"""
    app = app_takeover
    http = app.gateway.http
    runtime = SimpleNamespace(context=SimpleNamespace(actor_scope=app.scope, thread_id=app.thread_id, run_id=app.run_id))
    assert await request_browser_takeover.coroutine(reason="重试", runtime=runtime) == app.link
    ticket = urlsplit(app.link["url"]).fragment.removeprefix("ticket=")
    if previous == "returned":
        target = takeover.TakeoverTarget(app.turn_id, app.waitpoint["id"])
        token = "1" * 64
        await takeover.redeem_takeover(target, ticket, token)
        viewer = await takeover.get_takeover_viewer(target, token)
        await takeover.bind_takeover_connection(
            viewer, browser_view.BrowserViewState(instance_id="instance", connection_id="first", mode="agent")
        )
        await takeover.commit_takeover_phase(viewer, "instance", "first", "returned")
    else:
        monkeypatch.setattr(takeover, "_now", lambda: app.waitpoint["expires_at"])

    link = await request_browser_takeover.coroutine(reason="再次申请", runtime=runtime)
    body = {"ticket": ticket, "viewer_token": "2" * 64}
    rejected = await http.post(app.viewer + "/redeem", json=body)
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "browser_takeover_closed"
    current = urlsplit(link["url"])
    redeem = "/api/devices" + current.path + "/redeem"
    assert (await http.post(redeem, json=body)).status_code == 403
    body["ticket"] = current.fragment.removeprefix("ticket=")
    assert (await http.post(redeem, json=body)).status_code == 204


@pytest.mark.parametrize("change", [{"phase": "returned"}, {"connection": ["instance", "second"]}])
async def test_takeover_heartbeat_preserves_concurrent_return_or_reconnect(app_takeover, change):
    """交还或重连持锁时并发续租，心跳必须读取已经提交的新状态。"""
    app = app_takeover
    target = takeover.TakeoverTarget(app.turn_id, app.waitpoint["id"])
    token = "1" * 64
    await takeover.redeem_takeover(target, urlsplit(app.link["url"]).fragment.removeprefix("ticket="), token)
    async with app.gateway.sessions() as db:
        turn = await db.get(AgentTurn, app.turn_id)
        browser = {
            **turn.waitpoint["browser"],
            "connection": ["instance", "first"],
            "seen_at": takeover._now() - takeover.ACTIVITY_REFRESH_SECONDS,
        }
        turn.waitpoint = {**turn.waitpoint, "browser": browser}
        await db.commit()

    async with asyncio.TaskGroup() as group, app.gateway.sessions() as db, db.begin():
        turn = await AgentTurnRepository(db).get(app.turn_id, for_update=True)
        heartbeat = group.create_task(takeover.get_takeover_viewer(target, token))
        # 等待另一事务真正被本事务阻塞，避免依赖协程调度顺序。
        blocked = text("SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))")
        async with asyncio.timeout(5):
            while not await db.scalar(blocked):
                await asyncio.sleep(0.01)
        turn.waitpoint = {**turn.waitpoint, "browser": {**browser, **change, "seen_at": takeover._now()}}

    async with app.gateway.sessions() as db:
        saved = (await db.get(AgentTurn, app.turn_id)).waitpoint["browser"]
        assert saved["phase"] == change.get("phase", "viewing")
        assert saved["connection"] == change.get("connection", ["instance", "first"])
        assert heartbeat.result().browser == saved


async def _seed_neighbor_takeover(app, *, seen_at: int | None) -> None:
    """在同一用户下登记相邻 Turn 的接管会话。"""
    browser = {"phase": "viewing", "binding": {"api_key_id": app.app_key_id, "sandbox": [1, "cube-owner"]}}
    if seen_at is not None:
        browser["seen_at"] = seen_at
    async with app.gateway.sessions() as db:
        db.add(
            AgentTurn(
                id="neighbor-takeover-turn",
                thread_id=app.thread_id,
                uid=app.scope.uid,
                app_id=app.scope.app_id,
                status="completed",
                waitpoint={"kind": "browser_takeover", "browser": browser},
            )
        )
        await db.commit()


async def test_abandoned_takeover_session_does_not_block_new_redemption(app_takeover):
    """失去观看和控制活动的旧会话不再阻塞新的兑换。"""
    app = app_takeover
    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    ticket = urlsplit(snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment.removeprefix("ticket=")
    await _seed_neighbor_takeover(app, seen_at=None)
    redeemed = await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": "8" * 64})
    assert redeemed.status_code == 204, redeemed.text


async def test_active_takeover_session_still_blocks_new_redemption(app_takeover):
    """仍在观看或控制的相邻会话继续拒绝第二个兑换。"""
    app = app_takeover
    snapshot = await app.gateway.http.get(app.public, headers=app.headers)
    ticket = urlsplit(snapshot.json()["yuxi"]["waitpoint"]["url"]).fragment.removeprefix("ticket=")
    await _seed_neighbor_takeover(app, seen_at=int(utc_now().timestamp()))
    blocked = await app.gateway.http.post(app.viewer + "/redeem", json={"ticket": ticket, "viewer_token": "8" * 64})
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "browser_takeover_busy"
