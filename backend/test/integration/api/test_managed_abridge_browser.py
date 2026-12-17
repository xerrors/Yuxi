"""通过真实 HTTP、PostgreSQL 与 MCP 协议验证个人沙盒浏览器授权和宿主回调。"""

import asyncio
import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from psycopg.rows import dict_row
from sqlalchemy import func, select, update

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.extensions.devices import devices
from yuxi.api.routers.identity.sandbox import router as environment_router
from yuxi.api.routers.public_v1.agents import public_agents_router
from yuxi.api.routers.system import system
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.modules.abridge.integrations.sandbox.activity import browser_pause_checks
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.extensions.mcp.builtin import BUILTIN_MCP_SERVERS
from yuxi.modules.extensions.mcp.runtime import load_mcp_tools
from yuxi.modules.extensions.plugins import registry
from yuxi.modules.extensions.plugins.abridge.mcp import abridge_mcp_connection
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest, RunOwner
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.system.models import ConfigOption
from yuxi.modules.workspace.models import Project
from yuxi.sandbox_runner import main as runner
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError, PermissionDeniedError, StateConflictError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]

PUBLIC_ORIGIN = "https://bridge.example"
ISSUER = "https://yuxi.example/api/auth/provider"
ENDPOINT = "/api/v1/agents/managed-browser"
APP_HEADER = {"Authorization": "Bearer yxkey_app_one", "X-End-User-Id": "same-external-id"}


@contextmanager
def _without_device_plugin(monkeypatch):
    """撤下插件及其专属连接，保留业务配置和用户授权。"""
    with monkeypatch.context() as patch:
        remaining = tuple(plugin for plugin in registry.REGISTERED_PLUGINS if plugin.plugin_id != "abridge")
        patch.setattr(registry, "REGISTERED_PLUGINS", remaining)
        patch.delitem(BUILTIN_MCP_SERVERS, "abridge")
        registry.get_plugins.cache_clear()
        try:
            yield
        finally:
            registry.get_plugins.cache_clear()


@pytest.fixture
def issuer_key(monkeypatch, tmp_path):
    """两类个人请求均使用真实身份签发和隔离密钥。"""
    monkeypatch.delenv("ABRIDGE_ALLOW_INSECURE_HTTP", raising=False)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "issuer.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    for name, value in {
        "YUXI_OIDC_PROVIDER_ENABLED": "true",
        "YUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE": str(pem),
        "YUXI_OIDC_PROVIDER_ISSUER": ISSUER,
        "YUXI_OIDC_PROVIDER_CLIENT_ID": "bridge-test",
        "YUXI_OIDC_PROVIDER_CLIENT_SECRET": "fixture-client-secret" * 2,
        "YUXI_OIDC_PROVIDER_REDIRECT_URI": PUBLIC_ORIGIN + "/callback",
        "ABRIDGE_PUBLIC_ORIGIN": PUBLIC_ORIGIN,
    }.items():
        monkeypatch.setenv(name, value)
    return key


@pytest.mark.parametrize("lock_on_inspection", [1, 2])
async def test_browser_delegation_rechecks_account_after_inspection(monkeypatch, issuer_key, lock_on_inspection):
    """在查状态或登记前的实例核验期间锁定用户，不能再向 aBridge 发送该次请求。"""
    bridge, app = FastAPI(), FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(devices, prefix="/api")
    calls = []

    @bridge.get("/api/personal-browsers/status")
    async def status():
        calls.append("status")
        return {"version": 2, "enabled": True, "browser_origin": PUBLIC_ORIGIN, "binding": None}

    @bridge.post("/api/personal-browsers/provision")
    async def provision():
        calls.append("provision")
        return {}

    async with isolated_audit_store(monkeypatch) as (_, sessions), serve_http(bridge) as upstream, serve_http(app) as http:
        monkeypatch.setenv("ABRIDGE_URL", str(upstream.base_url).rstrip("/"))
        async with sessions.begin() as db:
            department = Department(name="Signing test")
            db.add(department)
            await db.flush()
            owner = User(uid="owner", username="owner", password_hash="!", department_id=department.id)
            db.add(owner)
        header = {"Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(owner.id), "auth_method": "password"})}
        instance = BrowserInstance(identity="1" * 64, installation_id="2" * 64, state="running")
        inspections = 0

        async def inspect(self, uid):
            nonlocal inspections
            inspections += 1
            if inspections == lock_on_inspection:
                async with sessions.begin() as db:
                    await db.execute(update(User).where(User.uid == uid).values(login_locked_until=utc_now() + timedelta(minutes=1)))
            return instance

        async def unbound(self, target):
            return {"status": "unbound"}

        monkeypatch.setattr(SandboxClient, "inspect_browser", inspect)
        monkeypatch.setattr(SandboxClient, "browser_status", unbound)
        result = await http.post("/api/devices/sandbox-browser/authorize", headers=header, json={"browser_token": instance.identity})
        assert calls == ([] if lock_on_inspection == 1 else ["status"])
        assert result.status_code == 403


@pytest.mark.parametrize("lost_receipt", [None, "before_binding", "after_binding"])
async def test_personal_browser_and_host_without_agent_plugin(monkeypatch, issuer_key, lost_receipt):
    """个人授权、直连和委托保留原实例与租约检查，APP 入口和旧配置均不可用。"""
    key = issuer_key
    bridge = FastAPI()
    registration = None
    guest_bound = False
    personal_installation = hashlib.sha256(b"personal-guest").hexdigest()

    def signed(request, purpose):
        """aBridge 端独立验证受众、用途和时效。"""
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            key.public_key(),
            algorithms=["RS256"],
            audience=PUBLIC_ORIGIN + request.url.path,
            issuer=ISSUER,
        )
        assert claims["purpose"] == purpose and claims["client_id"] == "bridge-test"
        assert claims["exp"] - claims["iat"] == 60
        assert claims["iat"] <= int(time.time())
        assert claims["sub"] == "owner"
        return claims

    @bridge.get("/api/personal-browsers/status")
    async def personal_status(request: Request):
        """个人已授权设备由 aBridge 返回。"""
        assert "name" not in signed(request, "abridge-personal-browser-status")
        return {
            "version": 2,
            "enabled": True,
            "browser_origin": PUBLIC_ORIGIN,
            "binding": registration,
        }

    @bridge.post("/api/personal-browsers/provision")
    async def register(request: Request):
        """只接受本人显式授权的一次登记。重复确认和只读查询不能重发票据。"""
        nonlocal registration
        claims = signed(request, "abridge-personal-browser-provision")
        assert claims["installation_id"] == personal_installation and claims["name"] == "owner"
        assert claims["revision"] == 0 and not claims["replace"] and registration is None
        registration = dict(installation_id=personal_installation, device_id="personal", revision=1, key_issued=False, status="offline")
        return {**registration, "bootstrap_token": "a" * 43}

    @bridge.post("/api/browser-host/activity")
    async def activity(request: Request):
        """宿主检查使用独立认证，插件撤下后仍能确认外部占用。"""
        assert request.headers["authorization"] == "Bearer " + "x" * 32
        assert await request.json() == {"installation_id": personal_installation}
        return {"busy": True}

    @bridge.get("/api/platform/devices")
    async def platform_devices(request: Request):
        """列表只接受专用的本人只读委托。"""
        claims = signed(request, "abridge-devices-read")
        assert claims["aud"] == PUBLIC_ORIGIN + "/api/platform/devices"
        assert claims["scope"] == "devices:read"
        assert not {"host_context", "installation_id", "revision", "name"}.intersection(claims)
        return {
            "devices": [
                {
                    "id": "personal",
                    "name": "本人浏览器",
                    "kind": "browser",
                    "status": "online",
                    "paused": False,
                    "platform": None,
                    "last_seen": None,
                    "private": "internal",
                }
            ]
        }

    mcp_calls = []

    @bridge.post("/mcp")
    async def mcp(request: Request):
        """仅工具加载测试可初始化 MCP，后续通知应被本地权限检查拒绝。"""
        mcp_calls.append(request.method)
        claims = signed(request, "abridge-delegation")
        assert claims["name"] == "owner" and claims["scope"] == "devices:read devices:operate"
        assert "host_context" not in claims and "installation_id" not in claims
        body = await request.json()
        assert body["method"] == "initialize"
        result = {
            "protocolVersion": body["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "aBridge fixture", "version": "1"},
        }
        return {"jsonrpc": "2.0", "id": body["id"], "result": result}

    async with isolated_audit_store(monkeypatch) as (_, sessions), serve_http(bridge) as upstream:
        async with sessions() as db:
            department = Department(name="Managed browser test")
            db.add(department)
            await db.flush()
            owner = User(uid="owner", username="owner", password_hash="!disabled", department_id=department.id)
            admin = User(uid="admin", username="admin", password_hash="!disabled", role="superadmin", department_id=department.id)
            db.add_all([owner, admin])
            await db.flush()
            personal_key = APIKey(
                key_hash=hashlib.sha256(b"yxkey_personal").hexdigest(),
                key_prefix="yxkey_",
                name="personal",
                user_id=owner.id,
                access_level="agents",
                created_by=owner.uid,
            )
            one = APIKey(
                key_hash=hashlib.sha256(b"yxkey_app_one").hexdigest(),
                key_prefix="yxkey_",
                name="one",
                user_id=owner.id,
                access_level="agents",
                app_id="app-one",
                created_by=owner.uid,
            )
            db.add_all(
                [
                    one,
                    personal_key,
                    ConfigOption(
                        key="abridge_options",
                        name="旧设备配置",
                        params={"fields": [{"key": "url", "type": "origin"}, {"key": "allow_shadow_managed_browser", "type": "boolean"}]},
                        value={"url": "https://retired.example", "allow_shadow_managed_browser": False},
                    ),
                ]
            )
            await db.commit()
            schema = await db.scalar(select(func.current_schema()))
        admin_header = {"Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(admin.id), "auth_method": "password"})}

        class FixtureRepository(SandboxRepository):
            """仅访问本例的隔离 schema。"""

            def connect(self):
                return psycopg.connect(
                    postgres_conninfo(os.environ["POSTGRES_URL"]), options=f"-c search_path={schema}", row_factory=dict_row
                )

        class CubeFixture(CubeSandboxProvider):
            """替换需要节点的两次调用，代次仍写入隔离 PostgreSQL。"""

            backend = "cube"

            def run_guest_program(self, uid, expected, *, owner, user, command, arguments, timeout, stdin_data=None, touch_idle=False):
                """单独记录本地进程存活和 aBridge 设备在线。"""
                assert uid == "owner" and expected == (1, "personal-guest") and owner is None
                assert command == "/usr/local/bin/python3" and user == "yuxi-browser"
                assert arguments[:2] == ["-I", "/opt/yuxi-browser/browser_runtime.py"]
                nonlocal guest_bound
                if revoke_on_check and arguments[-1] == "binding":
                    registration["status"] = "revoked"
                if arguments[-1] == "authorize":
                    assert touch_idle and registration is not None and not guest_bound
                    assert json.loads(stdin_data) == dict(
                        bootstrap_token="a" * 43, browser_origin=PUBLIC_ORIGIN, revision=1, device_id="personal"
                    )
                    registration.update(key_issued=True, status="online")
                    if lost_receipt == "before_binding":
                        return 1, b""
                    guest_bound = True
                    if lost_receipt == "after_binding":
                        return 1, b""
                else:
                    assert arguments[-1] == "binding" and stdin_data is None and not touch_idle
                if not guest_bound:
                    return 0, b'{"status":"unbound"}'
                guest = dict(status="running", browser_origin=PUBLIC_ORIGIN, device_id="personal", revision=1, connected=True)
                return 0, json.dumps(guest).encode()

        revoke_on_check = False
        cube = CubeFixture(repository=FixtureRepository())
        resumed = []
        monkeypatch.setattr(cube.adapter, "state", lambda env: "running" if resumed else "paused")
        monkeypatch.setattr(cube.adapter, "resume", lambda env: resumed.append(env.sandbox_id))
        monkeypatch.setattr(runner.app, "state", SimpleNamespace(provider=cube, token="fixture-bridge-runner-token"))
        monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "fixture-bridge-runner-token")
        app = FastAPI()
        app.add_exception_handler(DomainError, domain_error_handler)
        app.include_router(public_agents_router, prefix="/api")
        app.include_router(system, prefix="/api")
        app.include_router(devices, prefix="/api")
        app.include_router(environment_router, prefix="/api")
        monkeypatch.setenv("ABRIDGE_URL", str(upstream.base_url).rstrip("/"))
        monkeypatch.setenv("ABRIDGE_BROWSER_HOST_TOKEN", "x" * 32)
        async with serve_http(runner.app) as sandbox_http, serve_http(app) as http:
            monkeypatch.setenv("SANDBOX_RUNNER_URL", str(sandbox_http.base_url))
            option_path = "/api/system/config/options/abridge_options"
            # 存量配置不能进入表单、被管理员修改，或影响实际请求目标。
            listed = await http.get("/api/system/config/options", headers=admin_header)
            assert listed.status_code == 200 and all(item["key"] != "abridge_options" for item in listed.json()["options"])
            override = {"value": {"url": "https://override.example", "allow_shadow_managed_browser": True}}
            assert (await http.put(option_path, headers=APP_HEADER, json=override)).status_code == 403
            assert (await http.put(option_path, headers=admin_header, json=override)).status_code == 404
            assert (await http.post(ENDPOINT, headers=APP_HEADER)).status_code in (404, 405)
            assert ENDPOINT not in app.openapi()["paths"]
            uid = "owner"
            with _without_device_plugin(monkeypatch):
                owner_header = {
                    "Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(owner.id), "auth_method": "password"})
                }
                async with sessions.begin() as db:
                    db.add(
                        UserSandbox(uid="owner", sandbox_id="personal-guest", state="paused", envd_token="fixture", operation_id="create")
                    )
                endpoint = "/api/devices/sandbox-browser"
                authorize = endpoint + "/authorize"
                start = "/api/user/sandbox/start"
                assert (await http.post(start)).status_code == 401
                assert (await http.post(start, headers=APP_HEADER)).status_code == 403
                paused = await http.get("/api/user/sandbox", headers=owner_header)
                assert paused.json()["actions"]["start"]["enabled"]
                attempt = {"browser_token": "0" * 64}
                assert (await http.post(authorize, headers=owner_header, json=attempt)).status_code == 409
                assert not resumed and registration is None
                started = await http.post(start, headers=owner_header, json={"uid": "another"})
                assert started.status_code == 200 and started.json()["state"] == "running"
                assert resumed == ["personal-guest"] and registration is None
                assert "start" not in started.json()["actions"]
                assert (await http.post(authorize, headers=owner_header, json=attempt)).status_code == 409
                target_token = {"browser_token": started.json()["actions"]["browser"]["token"]}
                assert (await http.get(endpoint, headers=owner_header)).json() == {"status": "not_authorized"}
                assert registration is None
                approved = await http.post(authorize, headers=owner_header, json=target_token)
                if lost_receipt == "before_binding":
                    # 已兑换但本地未确认绑定，不能只凭服务端登记报告成功。
                    assert approved.status_code == 409
                    assert approved.json()["detail"]["code"] == "abridge_managed_browser_stale"
                    return
                assert approved.status_code == 200 and approved.json() == {"status": "authorized"}
                registration["status"] = "offline"
                assert (await http.get(endpoint, headers=owner_header)).json() == {"status": "authorized"}
                repeated = await http.post(authorize, headers=owner_header, json=target_token)
                assert repeated.status_code == 200 and repeated.json() == {"status": "authorized"}
                # 回读本地绑定期间发生撤权，即使没有换绑也不能报告授权成功。
                revoke_on_check = True
                revoked = await http.post(authorize, headers=owner_header, json=target_token)
                assert revoked.status_code == 403
                assert revoked.json()["detail"]["code"] == "abridge_managed_browser_revoked"
                revoke_on_check = False
                registration["status"] = "online"
                listing = await http.get("/api/devices?uid=another", headers=owner_header)
                assert not mcp_calls
                assert listing.status_code == 200
                assert listing.json()["state"] == "ready"
                assert [device["id"] for device in listing.json()["devices"]] == ["personal"]
                assert "private" not in listing.json()["devices"][0]

            async def check_access(request):
                """初始化后失权，SDK 写通知时的拒绝必须传回调用方。"""
                if request.method == "POST" and json.loads(request.content)["method"] != "initialize":
                    raise PermissionDeniedError("用户已失效")

            config = await abridge_mcp_connection(uid=uid, before_request=check_access)
            with pytest.raises(PermissionDeniedError, match="用户已失效"):
                await load_mcp_tools("abridge", {"transport": "streamable_http", **config}, redact_errors=False)

            async with sessions() as db:
                db.add(
                    Project(
                        id="project", uid=uid, name="Fixture", selection_status="implicit", workdir_path="project", directory_mode="managed"
                    )
                )
                await db.flush()
                thread = Session(thread_id="thread", uid=uid, app_id=None, agent_id="fixture", project_id="project")
                db.add(thread)
                await db.flush()
                db.add(AgentTurn(id="turn", thread_id=thread.thread_id, uid=uid, app_id=None))
                await db.flush()
                run = AgentRun(
                    id="run",
                    uid=uid,
                    thread_id="thread",
                    runtime_scope_id="thread",
                    agent_slug="fixture",
                    turn_id="turn",
                    session_record_id=thread.id,
                    app_id=None,
                    api_key_id=None,
                    status="running",
                    worker_id="managed-worker",
                    lease_expires_at=utc_now() + timedelta(minutes=2),
                )
                db.add(run)
                await db.commit()

            # Runner 不能只在收到 HTTP 请求时验租约。来宾程序真正启动前可能已换执行者。
            provider = CubeSandboxProvider(repository=FixtureRepository())

            def switch_worker_before_start(environment, *, before_start, **kwargs):
                with provider.repository.connect() as conn:
                    conn.execute("UPDATE agent_runs SET worker_id='successor' WHERE id='run'")
                before_start()
                pytest.fail("租约已切换，不能再执行来宾程序")

            with _without_device_plugin(monkeypatch), monkeypatch.context() as ownership:
                ownership.setattr(runner.app.state, "provider", provider)
                ownership.setattr(provider.adapter, "run_guest_program", switch_worker_before_start)
                sandbox = SandboxClient()
                instance = await sandbox.inspect_browser(uid)
                target = BrowserRequest(uid=uid, identity=instance.identity, owner=RunOwner(run_id="run", worker_id="managed-worker"))
                callback = "/api/devices/sandbox-browser/prepare"
                body = dict(
                    subject=uid,
                    scope="personal",
                    issuer=ISSUER,
                    client_id="bridge-test",
                    installation_id=instance.installation_id,
                    device_id="personal",
                    revision=1,
                    delegated=True,
                    browser_origin=PUBLIC_ORIGIN,
                    online=True,
                    host_context=json.dumps(dict(run_id="run", worker_id="managed-worker", api_key_id=None)),
                )
                host = {"Authorization": "Bearer " + "x" * 32}
                assert (await http.post(callback, json=body)).status_code == 403
                assert (
                    await http.post(callback, json={**body, "browser_origin": "https://other.example"}, headers=host)
                ).status_code == 409
                # API 与 Server 已开启宿主回调但 Runner 漏配时，不能承诺保活。
                assert (await http.post(callback, json=body, headers=host)).status_code == 409
                with provider.repository.connect() as db:
                    assert not provider.repository.environment(db, uid)["pause_check_required"]
                provider.pause_checks = browser_pause_checks()
                assert not await asyncio.to_thread(provider.pause_checks[0], personal_installation)
                assert (await http.post(callback, json=body, headers=host)).status_code == 204
                with provider.repository.connect() as db:
                    assert provider.repository.environment(db, uid)["pause_check_required"]
                assert (await http.post(callback, json={**body, "scope": "managed"}, headers=host)).status_code == 422
                assert (await http.post(callback, json={**body, "delegated": False}, headers=host)).status_code == 403
                # 个人 Key 在建会话的最终复核前撤销，不能沿用原授权。
                keyed = dict(body, host_context=json.dumps(dict(run_id="run", worker_id="managed-worker", api_key_id=personal_key.id)))
                async with sessions.begin() as db:
                    await db.execute(update(AgentRun).where(AgentRun.id == "run").values(api_key_id=personal_key.id))
                assert (await http.post(callback, json=keyed, headers=host)).status_code == 204
                async with sessions.begin() as db:
                    await db.execute(update(APIKey).where(APIKey.id == personal_key.id).values(is_enabled=False))
                assert (await http.post(callback, json={**keyed, "verify_only": True}, headers=host)).status_code == 403
                async with sessions.begin() as db:
                    await db.execute(update(AgentRun).where(AgentRun.id == "run").values(api_key_id=None))
                direct = {**body, "delegated": False}
                del direct["host_context"]
                assert (await http.post(callback, json=direct, headers=host)).status_code == 204
                assert (await http.post(callback, json={**direct, "delegated": True}, headers=host)).status_code == 403
                # 巡检先拿锁。请求必须等待锁释放并退回 Server 重审，不能沿用旧在线快照。
                with provider.repository.user_lock(uid) as locked:
                    pending = asyncio.create_task(http.post(callback, json=body, headers=host))
                    async with asyncio.timeout(4):
                        while not locked.execute(
                            "SELECT 1 FROM pg_locks w JOIN pg_locks h USING (locktype, database, classid, objid, objsubid) "
                            "WHERE h.pid=pg_backend_pid() AND h.locktype='advisory' AND NOT w.granted"
                        ).fetchone():
                            await asyncio.sleep(0.01)
                assert (await pending).status_code == 423
                # 锁等待超时也要允许 Server 重新鉴权并重试。缩短真实 PostgreSQL 的等待上限。
                user_lock = provider.repository.user_lock
                with user_lock(uid), monkeypatch.context() as contention:
                    contention.setattr(
                        provider.repository,
                        "user_lock",
                        lambda key, *, wait=True, timeout=None: user_lock(key, wait=wait, timeout=1 if timeout else None),
                    )
                    assert (await http.post(callback, json=body, headers=host)).status_code == 423
                    assert (await http.post(callback, json={**body, "verify_only": True}, headers=host)).status_code == 204
                with pytest.raises(StateConflictError) as denied:
                    await sandbox.browser_status(target)
                assert denied.value.code == "lease_lost"
                with pytest.raises(StateConflictError) as denied:
                    await sandbox.restore_browser(target, online=True)
                assert denied.value.code == "lease_lost"
                assert (await http.post(callback, json=body, headers=host)).status_code == 403
                assert (await http.post(callback, json={**body, "verify_only": True}, headers=host)).status_code == 403
                async with sessions.begin() as db:
                    await db.execute(update(UserSandbox).where(UserSandbox.uid == "owner").values(sandbox_id="replacement"))
                assert (await http.post(callback, json={**direct, "verify_only": True}, headers=host)).status_code == 409
