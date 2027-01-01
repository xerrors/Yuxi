"""真实 HTTP 和 PostgreSQL 证明个人 MCP OAuth 的隔离与撤销。"""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import socket
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from yuxi.api.dependencies.auth import get_db
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.extensions.mcp import mcp
from yuxi.modules.extensions.mcp.models import MCPConnection, MCPOAuthAttempt, MCPServer
from yuxi.modules.extensions.mcp.oauth_config import config_revision, decrypt
from yuxi.modules.extensions.mcp.oauth_runtime import PersonalMCPAuth
from yuxi.modules.extensions.mcp.oauth_service import MCPOAuthService
from yuxi.modules.extensions.mcp.service import resolve_runtime_mcp_tools
from yuxi.modules.identity.models import Department, RevokedAccessToken, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError, PermissionDeniedError, ResourceNotFoundError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def scenario(monkeypatch):
    """固定协议 oracle 校验 PKCE、resource 和刷新轮换，独立 schema 回读事实。"""
    schema = "pytest_mcp_oauth_" + uuid4().hex
    admin = create_async_engine(os.environ["POSTGRES_URL"])
    engine = create_async_engine(os.environ["POSTGRES_URL"], connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    root = f"http://127.0.0.1:{sock.getsockname()[1]}"
    issuer, resource = root + "/issuer", root + "/mcp"
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("MCP_OAUTH_LAB_HTTP_ORIGINS", root)
    monkeypatch.setenv("YUXI_PUBLIC_URL", root)
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(mcp, prefix="/api")
    codes, refreshes, identities = {}, {}, {}
    current = {
        "refresh_count": 0,
        "register_count": 0,
        "token_request_count": 0,
        "refresh_started": asyncio.Event(),
        "refresh_release": asyncio.Event(),
        "discovery_started": asyncio.Event(),
        "discovery_release": asyncio.Event(),
        "rejection_started": asyncio.Event(),
        "rejection_release": asyncio.Event(),
    }

    async def request_db():
        """HTTP 请求使用独立 session，复用真实 JWT 身份依赖。"""
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = request_db

    @app.get("/mcp")
    async def challenge():
        """公开资源挑战仅列出此 fixture 的受信授权服务器。"""
        return JSONResponse(
            {}, status_code=401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{root}/.well-known/oauth-protected-resource/mcp"'}
        )

    @app.get("/.well-known/oauth-protected-resource/mcp")
    async def resource_metadata():
        """固定资源，拒绝客户端请求其他 audience。"""
        if current.get("block_discovery"):
            current["discovery_started"].set()
            await current["discovery_release"].wait()
        return {"resource": resource, "authorization_servers": [current.get("issuer", issuer)]}

    @app.get("/.well-known/oauth-authorization-server/issuer")
    async def metadata():
        """发布固定授权服务器，不依赖被测代码生成端点。"""
        return {
            "issuer": issuer,
            "authorization_endpoint": root + "/authorize" + current.get("authorization_query", ""),
            "token_endpoint": root + "/token",
            "registration_endpoint": root + "/register",
            "code_challenge_methods_supported": current.get("pkce", ["S256"]),
            "token_endpoint_auth_methods_supported": ["none"],
        }

    @app.post("/register")
    async def register(request: Request):
        """动态注册结果必须跨用户复用。"""
        data = await request.json()
        assert data["redirect_uris"] == [root + "/api/system/mcp-servers/oauth/callback"]
        current["register_count"] += 1
        return {"client_id": "fixture-client"}

    @app.post("/token")
    async def token(request: Request):
        """真实授权码校验与一次性刷新令牌轮换。"""
        current["token_request_count"] += 1
        form = await request.form()
        assert form["resource"] == resource and form["client_id"] == "fixture-client"
        if form["grant_type"] == "authorization_code":
            expected = codes.pop(form["code"])
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            assert challenge == expected["code_challenge"][0]
            assert form["redirect_uri"] == root + "/api/system/mcp-servers/oauth/callback"
            subject = expected["subject"]
        else:
            if current.get("invalid_grant"):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            subject = refreshes.pop(form["refresh_token"])
            current["refresh_count"] += 1
            current["refresh_started"].set()
            if current.get("block_refresh"):
                await current["refresh_release"].wait()
        access, refresh = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        refreshes[refresh], identities[access] = subject, subject
        response = {"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": 3600}
        return response

    @app.post("/mcp")
    @app.post("/other-mcp")
    async def mcp_protocol(request: Request):
        """协议结果包含 token 对应员工，用于观察缓存隔离。"""
        if current.get("error_status"):
            return JSONResponse({}, status_code=current["error_status"])
        authorization = request.headers.get(current.get("auth_header", "authorization"), "").removeprefix("Bearer ")
        current.setdefault("received_credentials", []).append(authorization)
        if authorization == current.get("delayed_reject_token"):
            current["rejection_started"].set()
            await current["rejection_release"].wait()
            return JSONResponse({}, status_code=401)
        if authorization not in identities or current.get("reject_access"):
            return JSONResponse({}, status_code=401)
        payload = await request.json()
        if "id" not in payload:
            return Response(status_code=202)
        method = payload["method"]
        previous_method = current.get("last_mcp_method")
        current["last_mcp_method"] = method
        if method == "initialize":
            result = {
                "protocolVersion": payload["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        elif method == "tools/list":
            current.setdefault("listed_paths", []).append(request.url.path)
            current.setdefault("discovery_origins", []).append(str(request.base_url).rstrip("/"))
            current["tool_list_count"] = current.get("tool_list_count", 0) + 1
            # SDK 在成功 tools/call 后读取目录校验结果；本用例串行执行协议会话。
            if previous_method != "tools/call":
                current["discovery_count"] = current.get("discovery_count", 0) + 1
            result = {
                "tools": [
                    {"name": name, "description": "查询本人", "inputSchema": {"type": "object", "properties": {}}}
                    for name in current.get("tool_names", ["my_attendance"])
                ]
            }
        elif method == "tools/call":
            assert payload["params"]["name"] in current.get("tool_names", ["my_attendance"])
            current["tool_call_count"] = current.get("tool_call_count", 0) + 1
            result = {"content": [{"type": "text", "text": identities[authorization]}], "isError": False}
        else:
            raise AssertionError(method)
        return {"jsonrpc": "2.0", "id": payload["id"], "result": result}

    sse_sessions = {}

    @app.get("/sse")
    async def sse_connection(request: Request):
        """SSE 使用独立队列回传协议消息，认证仍由每次请求提供。"""
        if current.get("error_status"):
            return JSONResponse({}, status_code=current["error_status"])
        credential = request.headers.get(current.get("auth_header", "authorization"), "").removeprefix("Bearer ")
        if credential not in identities:
            return JSONResponse({}, status_code=401)
        session = uuid4().hex
        queue = sse_sessions[session] = asyncio.Queue()

        async def events():
            """只发布同来源 endpoint，并在断开时释放队列。"""
            try:
                yield f"event: endpoint\ndata: {root}/sse/messages?session_id={session}\n\n"
                while True:
                    yield "event: message\ndata: " + await queue.get() + "\n\n"
            finally:
                sse_sessions.pop(session, None)

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.post("/sse/messages")
    async def sse_message(request: Request, session_id: str):
        """复用同一独立协议 oracle 验证 SSE POST 身份。"""
        result = await mcp_protocol(request)
        if isinstance(result, Response):
            return result
        await sse_sessions[session_id].put(json.dumps(result))
        return Response(status_code=202)

    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="critical", access_log=False))
    task = None
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as conn:
            for model in (Department, User, RevokedAccessToken, MCPServer, MCPConnection, MCPOAuthAttempt):
                await conn.run_sync(lambda sync, model=model: model.__table__.create(sync))
        async with factory() as db:
            department = Department(name="fixture", description="fixture")
            db.add(department)
            await db.flush()
            users = [
                User(username=name, uid=name, password_hash="unused", role=role, department_id=department.id)
                for name, role in [("alice", "user"), ("bob", "user"), ("admin", "superadmin")]
            ]
            db.add_all(users)
            await db.flush()
            db.add(
                MCPServer(
                    slug="fixture",
                    name="Fixture",
                    transport="streamable_http",
                    url=resource,
                    auth_mode="oauth",
                    oauth_config={"issuer_url": issuer, "registration": "dynamic", "scopes": "default"},
                    created_by="admin",
                    updated_by="admin",
                )
            )
            await db.commit()
            headers = {
                user.uid: {"Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})}
                for user in users
            }
        from yuxi.infrastructure.postgres.manager import pg_manager

        @asynccontextmanager
        async def runtime_session():
            """运行时使用同一独立数据库，但每次出站重新开 session。"""
            async with factory() as db:
                yield db

        monkeypatch.setattr(pg_manager, "get_async_session_context", runtime_session)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=root, follow_redirects=False, trust_env=False) as http:
            yield {
                "http": http,
                "app": app,
                "db": factory,
                "schema": schema,
                "headers": headers,
                "codes": codes,
                "identities": identities,
                "current": current,
                "root": root,
                "users": users,
            }
    finally:
        if task:
            server.should_exit = True
            await asyncio.wait_for(task, 10)
        sock.close()
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def begin(scenario, user="alice", *, subject=None):
    """授权入口产生挑战；独立 provider 随后核对。"""
    response = await scenario["http"].post("/api/system/mcp-servers/fixture/connection", headers=scenario["headers"][user])
    assert response.status_code == 200, response.text
    params = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    assert params["code_challenge_method"] == ["S256"]
    code = secrets.token_urlsafe(24)
    scenario["codes"][code] = {**params, "subject": subject or user}
    return {"state": params["state"][0], "code": code}


async def finish(scenario, params, user="alice"):
    """真实 HTTP 回调和当前 JWT 确认组成完整个人授权。"""
    callback = await scenario["http"].get("/api/system/mcp-servers/oauth/callback", params=params)
    assert callback.status_code == 302
    query = parse_qs(urlsplit(callback.headers["location"]).query)
    if "mcp_oauth_error" in query:
        return query
    result = await scenario["http"].post(
        "/api/system/mcp-servers/oauth/complete", json={"result": query["mcp_oauth_result"][0]}, headers=scenario["headers"][user]
    )
    return result


async def test_personal_tools_use_own_identity_and_old_tool_stops_after_disconnect(scenario):
    """两个真实 token 返回不同员工，缓存不能串用且旧工具不能绕过断开。"""
    from yuxi.modules.agents.runtime.context import BaseContext

    alice_context, bob_context = BaseContext(uid="alice"), BaseContext(uid="bob")
    assert alice_context.mcp_tools is not bob_context.mcp_tools
    assert (await finish(scenario, await begin(scenario))).status_code == 200
    alice = (await resolve_runtime_mcp_tools(["fixture"], uid=alice_context.uid, run_tools=alice_context.mcp_tools))["fixture"][0]
    assert "alice" in str(await alice.ainvoke({}))
    assert (await finish(scenario, await begin(scenario, "bob"), "bob")).status_code == 200
    bob = (await resolve_runtime_mcp_tools(["fixture"], uid=bob_context.uid, run_tools=bob_context.mcp_tools))["fixture"][0]
    assert "bob" in str(await bob.ainvoke({}))
    assert "alice" in str(await alice.ainvoke({}))
    assert scenario["current"]["register_count"] == 1
    response = await scenario["http"].delete("/api/system/mcp-servers/fixture/connection", headers=scenario["headers"]["alice"])
    assert response.status_code == 200
    with pytest.raises(Exception, match="连接|ExceptionGroup|TaskGroup"):
        await alice.ainvoke({})
    assert "bob" in str(await bob.ainvoke({}))
    async with scenario["db"]() as db:
        connection = await db.scalar(select(MCPConnection).where(MCPConnection.user_id == scenario["users"][0].id))
        assert connection.status == "disconnected" and connection.credentials is None


@pytest.mark.parametrize("auth_mode", ["oauth", "bearer"])
async def test_personal_catalog_can_list_disabled_server_but_cannot_use_tools(scenario, auth_mode):
    """管理目录可以查看停用服务，执行端及同一目录客户端都不能绕过服务或工具开关。"""
    if auth_mode == "oauth":
        assert (await finish(scenario, await begin(scenario))).status_code == 200
    async with scenario["db"]() as db:
        server = await db.scalar(select(MCPServer))
        if auth_mode == "bearer":
            server.auth_mode, server.oauth_config = auth_mode, None
            await db.commit()
            secret = secrets.token_urlsafe(24)
            scenario["identities"][secret] = "alice"
            await MCPOAuthService(db).save_credentials("fixture", scenario["users"][0].id, secret, config_revision(server))
        revision = config_revision(server)
        server.enabled = 0
        await db.commit()

    http = scenario["http"]
    management = PersonalMCPAuth("fixture", "alice", revision, auth_mode=auth_mode, management=True)
    runtime = PersonalMCPAuth("fixture", "alice", revision, auth_mode=auth_mode)
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "my_attendance", "arguments": {}}}
    response = await http.post("/mcp", auth=management, json=listing)
    assert response.status_code == 200 and response.json()["result"]["tools"][0]["name"] == "my_attendance"
    for auth, payload in ((runtime, listing), (management, call)):
        with pytest.raises(ResourceNotFoundError, match="连接器不存在或已停用"):
            await http.post("/mcp", auth=auth, json=payload)

    async with scenario["db"]() as db:
        server = await db.scalar(select(MCPServer))
        assert server.enabled == 0
        server.enabled = 1
        server.disabled_tools = ["my_attendance"]
        await db.commit()
    with pytest.raises(PermissionDeniedError, match="连接器工具已停用"):
        await http.post("/mcp", auth=management, json=call)
    assert scenario["current"].get("tool_call_count", 0) == 0


async def test_concurrent_refresh_rotates_once_and_disconnect_wins(scenario):
    """真实行锁令两个调用共享一次轮换，随后撤销不保留刷新结果。"""
    assert (await finish(scenario, await begin(scenario))).status_code == 200
    async with scenario["db"]() as db:
        row = await db.scalar(select(MCPConnection))
        previous = decrypt(row.credentials)["refresh_token"]
        row.expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()

    async def access():
        """每个 worker 使用独立数据库事务。"""
        async with scenario["db"]() as db:
            return await MCPOAuthService(db).access_token("fixture", "alice", catalog=False)

    left, right = await asyncio.gather(access(), access())
    assert left == right and scenario["current"]["refresh_count"] == 1
    async with scenario["db"]() as db:
        row = await db.scalar(select(MCPConnection))
        assert decrypt(row.credentials)["refresh_token"] != previous
        row.expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()
    scenario["current"]["refresh_started"].clear()
    scenario["current"]["block_refresh"] = True
    refreshing = asyncio.create_task(access())
    await asyncio.wait_for(scenario["current"]["refresh_started"].wait(), 5)
    disconnecting = asyncio.create_task(
        scenario["http"].delete("/api/system/mcp-servers/fixture/connection", headers=scenario["headers"]["alice"])
    )
    await asyncio.sleep(0.05)
    assert not disconnecting.done()
    scenario["current"]["refresh_release"].set()
    await refreshing
    assert (await disconnecting).status_code == 200
    async with scenario["db"]() as db:
        row = await db.scalar(select(MCPConnection))
        assert row.credentials is None and row.status == "disconnected"


@pytest.mark.parametrize("field,value", [("pkce", ["plain"]), ("issuer", "https://evil.example")])
async def test_discovery_rejects_untrusted_issuer_and_missing_pkce(scenario, field, value):
    """远端元数据不能替换超管信任根或取消 PKCE。"""
    scenario["current"][field] = value
    response = await scenario["http"].post("/api/system/mcp-servers/fixture/connection", headers=scenario["headers"]["alice"])
    assert response.status_code == 502
    async with scenario["db"]() as db:
        assert await db.scalar(select(MCPOAuthAttempt)) is None


async def test_waiting_worker_rechecks_tool_revocation_after_refresh_lock(scenario):
    """等待刷新锁期间撤销工具，等待者不能使用锁前的旧策略。"""
    assert (await finish(scenario, await begin(scenario))).status_code == 200
    async with scenario["db"]() as db:
        revision = config_revision(await db.scalar(select(MCPServer)))
    async with scenario["db"]() as db:
        row = await db.scalar(select(MCPConnection))
        row.expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()
    scenario["current"]["block_refresh"] = True

    async def refresh():
        """首个 worker 持有连接锁，阻塞在真实 token HTTP 请求。"""
        async with scenario["db"]() as db:
            return await MCPOAuthService(db).access_token("fixture", "alice", catalog=False)

    refreshing = asyncio.create_task(refresh())
    await asyncio.wait_for(scenario["current"]["refresh_started"].wait(), 5)

    async def call_tool():
        """直接发送实际 tools/call，避免 SDK 的前置 initialize 掩盖等待竞态。"""
        auth = PersonalMCPAuth("fixture", "alice", revision)
        async with httpx.AsyncClient(auth=auth, trust_env=False) as http:
            return await http.post(
                scenario["root"] + "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "my_attendance", "arguments": {}},
                },
            )

    waiting = asyncio.create_task(call_tool())
    await asyncio.sleep(0.1)
    assert not waiting.done()
    async with scenario["db"]() as db:
        server = await db.scalar(select(MCPServer))
        server.disabled_tools = ["my_attendance"]
        await db.commit()
    scenario["current"]["refresh_release"].set()
    await refreshing
    with pytest.raises(PermissionDeniedError, match="连接器工具已停用"):
        await waiting
    assert scenario["current"].get("tool_call_count", 0) == 0
