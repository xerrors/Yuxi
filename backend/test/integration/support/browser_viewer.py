"""沙盒浏览器测试共享真实 Runner、隔离 PostgreSQL 和模拟的 Cube 来宾。"""

import asyncio
import hmac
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
from yuxi.modules.sandbox.browser import browser_identity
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
    state = SimpleNamespace(started=True, input_enabled=False, disconnected=asyncio.Event(), wire_headers=[], on_connect=None)
    identity = browser_identity("owner", 7, "cube-owner")
    key = hmac.digest(b"fixture-envd", b"yuxi-viewer-v1:" + identity.encode(), "sha256")

    def guest(environment, **options):
        """只允许显式启动和查询经 envd 进入来宾。"""
        assert environment.sandbox_id == "cube-owner"
        options["before_start"]()
        assert options["user"] == "yuxi-browser" and options["command"] == "/usr/local/bin/python3"
        action = options["arguments"][-1]
        assert options["arguments"] == ["-I", "/opt/yuxi-browser/browser_runtime.py", action]
        assert action in {"start", "status"}
        assert options.get("stdin_data") == (key if action == "start" else None)
        calls.append({"action": action})
        if action == "start":
            state.started = True
        return 0, json.dumps({"status": "ready" if state.started else "stopped"}).encode()

    proxy = FastAPI()

    @proxy.websocket("/view")
    async def upstream(websocket: WebSocket):
        """模拟配套显示通道，确认内部路由、单次连接签名和可操作模式。"""
        headers = dict(websocket.headers)
        state.wire_headers.append(headers)
        assert headers["e2b-sandbox-id"] == "cube-owner" and headers["e2b-sandbox-port"] == "6081"
        assert headers["e2b-traffic-access-token"] == "fixture-traffic"
        assert not websocket.query_params and not {"x-api-key", "x-access-token", "authorization"} & headers.keys()
        if not state.started:
            await websocket.close()
            return
        await websocket.accept()
        salt = secrets.token_bytes(32)
        challenge = await websocket.receive_bytes() + salt
        await websocket.send_bytes(salt + hmac.digest(key, b"guest" + challenge, "sha256"))
        proof = await websocket.receive_bytes()
        assert proof == proof[:1] + hmac.digest(key, proof[:1] + challenge, "sha256")
        state.input_enabled = proof[:1] == b"w"
        state.disconnected.clear()
        if state.on_connect:
            state.on_connect()
        try:
            await websocket.send_bytes(b"RFB 003.008\n")
            while True:
                data = await websocket.receive()
                if data["type"] == "websocket.disconnect":
                    break
                if data["bytes"] == b"idle":
                    await websocket.close(4001)
                    return
                await websocket.send_bytes(data["bytes"])
        except WebSocketDisconnect:
            pass
        finally:
            state.input_enabled = False
            state.disconnected.set()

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
