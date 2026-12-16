"""沙盒浏览器测试共享真实 Runner、隔离 PostgreSQL 和模拟的 Cube 来宾。"""

import asyncio
import json
import secrets
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest_asyncio
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from psycopg import sql
from sqlalchemy import text

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.modules.identity.models import Department, User
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.cube.adapter import CubeAdapter, CubeConfig
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.sandbox_runner import main as runner


@pytest_asyncio.fixture
async def viewer_runner(monkeypatch, tmp_path):
    """只替换外部 Cube 节点，真实经过 Runner 鉴权、私有代理、用户锁与条件更新。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    calls = []
    state = SimpleNamespace(
        started=True, input_enabled=False, connection_id=None, disconnected=asyncio.Event(), wire_headers=[], token=None
    )
    instance = secrets.token_urlsafe(24)
    loop = asyncio.get_running_loop()

    def guest(environment, **options):
        """来宾只接受本人的固定程序，并拒绝重连前的输入请求。"""
        assert environment.sandbox_id == "cube-owner"
        options["before_start"]()
        assert options["user"] == "yuxi-browser" and options["command"] == "/usr/local/bin/python3"
        if options["arguments"][1] == "/opt/yuxi-browser/browser_runtime.py":
            action = options["arguments"][-1]
            assert action in {"start", "status"}
            assert options.get("stdin_data") is None
            calls.append({"action": action})
            if action == "start":
                state.started = True
            return 0, json.dumps({"status": "ready" if state.started else "stopped"}).encode()
        assert options["arguments"] == ["-I", "/opt/yuxi-browser/browser_view.py", "request"]
        request = json.loads(options["stdin_data"])
        calls.append(request)
        action = request["action"]
        if not state.started:
            return 1, b'{"status":"failed","error":{"code":"browser_not_started"}}'
        if action == "connect":
            state.connection_id = secrets.token_urlsafe(24)
            state.token = secrets.token_urlsafe(32)
            state.input_enabled = False
        elif (request["instance_id"], request["connection_id"]) != (instance, state.connection_id):
            return 1, b'{"status":"failed","error":{"code":"stale_connection"}}'
        elif action in {"takeover", "release", "disconnect"}:
            state.input_enabled = action == "takeover"
        result = {"instance_id": instance, "connection_id": state.connection_id, "input_enabled": state.input_enabled}
        if action == "connect":
            result["token"] = state.token
        elif action == "disconnect":
            state.connection_id = None
            loop.call_soon_threadsafe(state.disconnected.set)
        return 0, json.dumps(result).encode()

    proxy = FastAPI()

    @proxy.websocket("/view")
    async def upstream(websocket: WebSocket):
        """真实私有 WS 检查路由头、票据与控制面凭据隔离。"""
        headers = dict(websocket.headers)
        state.wire_headers.append(headers)
        assert headers["authorization"] == f"Bearer {state.token}"
        assert headers["e2b-sandbox-id"] == "cube-owner" and headers["e2b-sandbox-port"] == "6081"
        assert headers["e2b-traffic-access-token"] == "fixture-traffic"
        assert not websocket.query_params and "x-api-key" not in headers and "x-access-token" not in headers
        await websocket.accept()
        try:
            await websocket.send_bytes(b"RFB 003.008\n")
            while True:
                await websocket.send_bytes(await websocket.receive_bytes())
        except WebSocketDisconnect:
            return

    async with isolated_audit_store(monkeypatch) as (_, sessions), serve_http(proxy) as proxy_http:
        async with sessions() as db:
            schema = await db.scalar(text("SELECT current_schema()"))
            department = Department(name="Viewer fixture")
            db.add(department)
            await db.flush()
            owner = User(uid="owner", username="view-owner", department_id=department.id, password_hash="!disabled")
            db.add(owner)
            db.add(
                UserSandbox(
                    uid=owner.uid,
                    generation=7,
                    sandbox_id="cube-owner",
                    state="running",
                    envd_token="fixture-envd",
                    traffic_token="fixture-traffic",
                    operation_id="fixture",
                )
            )
            await db.commit()
        repository = SandboxRepository()
        unscoped_connect = repository.connect

        @contextmanager
        def scoped_connect():
            """让同步 Runner 使用本用例的数据库 schema。"""
            with unscoped_connect() as connection:
                connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                yield connection

        monkeypatch.setattr(repository, "connect", scoped_connect)
        adapter = CubeAdapter(CubeConfig(proxy_node_ip="127.0.0.1", proxy_port=proxy_http.base_url.port, api_key="fixture-control"))
        monkeypatch.setattr(adapter, "run_guest_program", guest)
        monkeypatch.setattr(adapter, "state", lambda _: "running")
        provider = CubeSandboxProvider(adapter, repository)
        runner_token = secrets.token_urlsafe(32)
        monkeypatch.setattr(SandboxClient, "_prepare_mount", AsyncMock())
        # 整体替换，避免 Starlette State 清理临时属性失败后污染后续用例。
        monkeypatch.setattr(runner.app, "state", SimpleNamespace(token=runner_token, provider=provider))
        monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", runner_token)
        async with serve_http(runner.app) as http:
            monkeypatch.setenv("SANDBOX_RUNNER_URL", str(http.base_url))
            yield SimpleNamespace(
                http=http,
                sessions=sessions,
                owner=owner,
                calls=calls,
                state=state,
                provider=provider,
                repository=repository,
                auth={"Authorization": f"Bearer {runner_token}"},
                url=str(http.base_url).replace("http://", "ws://").rstrip("/") + "/v1/browser-viewer/view?uid=owner",
            )
