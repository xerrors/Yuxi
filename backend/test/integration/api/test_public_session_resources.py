"""真实 HTTP 验证统一会话资源、接收回执和活动时间。"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.public_v1.agents import public_agents_router
from yuxi.api.routers.system import system
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.services.definitions import ensure_default_agent_definition
from yuxi.modules.identity.models import Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.models.providers.cache import model_cache
from yuxi.modules.system.models import ConfigOption
from yuxi.modules.system.options import system_options
from yuxi.modules.system.services import options
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.runtime_paths import runtime_workspace_path
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@dataclass(frozen=True, repr=False)
class SessionAPI:
    """通过隔离 HTTP 服务发请求，使用同一 Schema 的新连接回读结果。"""

    client: httpx.AsyncClient
    sessions: async_sessionmaker
    admin_headers: dict[str, str]
    user_headers: dict[str, str]


def _headers(user: User) -> dict[str, str]:
    token = AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def session_api(monkeypatch, tmp_path):
    """每例独占 Schema、工作目录与配置缓存，使用临时用户的真实 JWT。"""
    namespace = uuid.uuid4().hex
    monkeypatch.setenv("YUXI_INSTANCE_ID", namespace)
    monkeypatch.setenv("JWT_SECRET_KEY", uuid.uuid4().hex)
    monkeypatch.setattr(options, "OPTION_CACHE_PREFIX", f"pytest:{namespace}:options:")
    monkeypatch.setattr(options, "OPTION_CACHE_VERSION_PREFIX", f"pytest:{namespace}:versions:")
    monkeypatch.setattr(model_cache, "get_model_info", lambda spec: SimpleNamespace(model_type="chat") if spec == "test:chat" else None)
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(public_agents_router, prefix="/api")
    app.include_router(system, prefix="/api")
    with TemporaryDirectory(dir=tmp_path) as root:
        monkeypatch.setenv("YUXI_USER_DATA_DIR", root)
        async with isolated_audit_store(monkeypatch) as (_, sessions):
            async with sessions() as db:
                department = Department(name="会话测试")
                db.add(department)
                await db.flush()
                admin = User(uid="owner", username="owner", role="superadmin", password_hash="fixture", department_id=department.id)
                user = User(uid="member", username="member", role="user", password_hash="fixture", department_id=department.id)
                config = ConfigOption(
                    key=system_options.key, name=system_options.name, params=system_options.params, value={"default_model": "test:chat"}
                )
                db.add_all([admin, user, config])
                await ensure_default_agent_definition(db, created_by=admin.uid)
            try:
                async with serve_http(app) as client:
                    yield SessionAPI(client, sessions, _headers(admin), _headers(user))
            finally:
                redis = await options.get_async_redis_client()
                await redis.delete(
                    options.OPTION_CACHE_PREFIX + system_options.key, options.OPTION_CACHE_VERSION_PREFIX + system_options.key
                )


async def test_public_error_and_media_projections_preserve_stored_resources(session_api: SessionAPI):
    """真实 HTTP 隐藏解释器转储、保留原始错误并按音频字节响应。"""
    test_client, headers = session_api.client, session_api.user_headers
    created = await test_client.post(
        "/api/v1/agents/sessions",
        json={"agent_id": "default-chatbot", "title": "resource-projections"},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    turn_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    stored_error = "Token <ContextVar name='input_messages' at 0x12345678> belongs to another Context"
    async with session_api.sessions() as db:
        session = await db.scalar(select(Session).where(Session.thread_id == session_id))
        project = await db.get(Project, session.project_id)
        workspace = Workspace(session.uid)
        file_path = f"/{project.workdir_path.strip('/')}/recording.txt"
        turn = AgentTurn(id=turn_id, thread_id=session_id, uid=session.uid, status="failed", finished_at=utc_now())
        db.add(turn)
        await db.flush()
        db.add(
            AgentRun(
                id=run_id,
                thread_id=session_id,
                runtime_scope_id=session.tree_root_thread_id,
                session_record_id=session.id,
                turn_id=turn_id,
                uid=session.uid,
                agent_slug="default-chatbot",
                status="failed",
                error_type="worker_error",
                error_message=stored_error,
                finished_at=utc_now(),
            )
        )
        await db.flush()
        turn.current_run_id = turn.result_run_id = run_id
        await db.commit()

    audio = b"RIFF\x10\x00\x00\x00WAVEfmt "
    workspace.replace_authorized_file(file_path, audio)
    base = f"/api/v1/agents/sessions/{session_id}"
    artifact = await test_client.get(f"{base}/artifacts/{runtime_workspace_path(file_path).lstrip('/')}", headers=headers)
    assert artifact.status_code == 200, artifact.text
    assert artifact.content == audio
    assert artifact.headers["content-type"] == "audio/wav"
    for error, expected in ((stored_error, "执行未能完成，请稍后重试。"), ("权限已撤销", "权限已撤销")):
        async with session_api.sessions() as db:
            run = await db.get(AgentRun, run_id)
            run.error_message = error
            await db.commit()
        run_response = await test_client.get(f"{base}/runs/{run_id}", headers=headers)
        turn_response = await test_client.get(f"{base}/turns/{turn_id}", headers=headers)
        assert run_response.status_code == turn_response.status_code == 200
        assert run_response.json()["error_message"] == expected
        assert turn_response.json()["error"]["message"] == expected
        async with session_api.sessions() as db:
            assert (await db.get(AgentRun, run_id)).error_message == error


async def test_session_resource_operations_preserve_identity_and_activity(session_api: SessionAPI):
    """创建、读取、列表与更新共用模型，展示更新不伪造执行活动。"""
    test_client, admin_headers = session_api.client, session_api.admin_headers
    for title in ("资源甲", "资源乙"):
        response = await test_client.post(
            "/api/v1/agents/sessions",
            json={"agent_id": "default-chatbot", "title": title},
            headers={**admin_headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 201, response.text
        created = response.json()
        assert created["object"] == "agent.session"
        assert created["status"] == "idle"
        assert created["agent"]["model"]
        assert created["yuxi"]["receipt"]["status"] == "accepted"
        assert created["yuxi"]["receipt"]["session_id"] == created["id"]
        assert not {"thread_id", "agent_id", "status", "metadata", "input_id"} & created["yuxi"].keys()
    target = created["id"]
    before = (await test_client.get(f"/api/v1/agents/sessions/{target}", headers=admin_headers)).json()
    changed = await test_client.post(
        f"/api/v1/agents/sessions/{target}",
        json={"yuxi": {"title": "更名", "is_pinned": True}},
        headers=admin_headers,
    )
    assert changed.status_code == 200, changed.text
    updated = changed.json()
    assert updated.keys() == before.keys() == created.keys()
    assert updated["yuxi"].keys() == before["yuxi"].keys() == created["yuxi"].keys()
    assert updated["yuxi"]["title"] == "更名"
    assert updated["agent"] == before["agent"] == created["agent"]
    assert updated["last_active_at"] == before["last_active_at"]
    assert (await test_client.patch(f"/api/v1/agents/sessions/{target}", json={}, headers=admin_headers)).status_code == 405
    assert (
        await test_client.post(f"/api/v1/agents/sessions/{target}", json={"model_spec": "old"}, headers=admin_headers)
    ).status_code == 422
    listed = await test_client.get("/api/v1/agents/sessions", params={"limit": 1}, headers=admin_headers)
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert page["object"] == "list"
    assert len(page["data"]) == 1
    assert page["data"][0].keys() == before.keys()
    next_page = await test_client.get("/api/v1/agents/sessions", params={"limit": 1, "after": page["last_id"]}, headers=admin_headers)
    assert next_page.status_code == 200, next_page.text
    assert next_page.json()["data"][0]["id"] != page["data"][0]["id"]
    invalid = await test_client.get("/api/v1/agents/sessions", params={"after": str(uuid.uuid4())}, headers=admin_headers)
    assert invalid.status_code == 400
    foreign_cursor = await test_client.get("/api/v1/agents/sessions", params={"after": target}, headers=session_api.user_headers)
    assert foreign_cursor.status_code == 400
    pinned = await test_client.get("/api/v1/agents/sessions", params={"is_pinned": True, "limit": 100}, headers=admin_headers)
    assert pinned.status_code == 200, pinned.text
    assert target in {item["id"] for item in pinned.json()["data"]}
    assert all(item["yuxi"]["is_pinned"] for item in pinned.json()["data"])
    viewed = await test_client.post(f"/api/v1/agents/sessions/{target}/viewed", headers=admin_headers)
    assert viewed.status_code == 200, viewed.text
    assert viewed.json()["last_active_at"] == before["last_active_at"]
    archived = await test_client.post(f"/api/v1/agents/sessions/{target}/archive", headers=admin_headers)
    assert archived.status_code == 200, archived.text
    assert archived.json()["yuxi"]["archived"] is True
    assert archived.json()["status"] == "idle"


async def test_merged_steer_receipts_advance_session_activity(session_api: SessionAPI):
    """同一 pending Input 的第二次接收仍推进活动时间，列表与详情一致。"""
    test_client, headers = session_api.client, session_api.user_headers
    created = await test_client.post(
        "/api/v1/agents/sessions",
        json={"agent_id": "default-chatbot"},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    async with session_api.sessions() as db:
        await db.execute(update(Session).where(Session.thread_id == session_id).values(queue_paused=True))
        await db.commit()
    receipts = []
    for text in ("first steer", "second steer"):
        response = await test_client.post(
            f"/api/v1/agents/sessions/{session_id}/events",
            json={
                "events": [
                    {
                        "type": "agent.session.input.message",
                        "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
                        "yuxi": {"mode": "steer"},
                    }
                ]
            },
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 202, response.text
        receipts.append(response.json())
    assert receipts[0]["input_id"] != receipts[1]["input_id"]
    assert receipts[0]["event_id"] != receipts[1]["event_id"]
    first_at = datetime.now(UTC) + timedelta(seconds=10)
    second_at = first_at + timedelta(seconds=2)
    async with session_api.sessions() as db:
        await db.execute(update(AgentInput).where(AgentInput.id == receipts[0]["input_id"]).values(created_at=first_at))
        for receipt, timestamp in zip(receipts, (first_at, second_at), strict=True):
            await db.execute(update(AgentInputReceipt).where(AgentInputReceipt.id == receipt["event_id"]).values(created_at=timestamp))
        await db.commit()
    detail = await test_client.get(f"/api/v1/agents/sessions/{session_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["last_active_at"] == int(second_at.timestamp())
    listed = await test_client.get("/api/v1/agents/sessions", headers=headers, params={"limit": 100})
    assert listed.status_code == 200, listed.text
    resource = next(item for item in listed.json()["data"] if item["id"] == session_id)
    assert resource == detail.json()


async def test_title_search_finds_empty_sessions_and_preserves_user_scope(session_api: SessionAPI):
    """真实 HTTP 按标题检索无消息会话，保持分页、归档和用户隔离。"""
    test_client, admin_headers = session_api.client, session_api.admin_headers
    prefix = f"GUI标题_{uuid.uuid4().hex}"
    created = []
    for headers, suffix in [(admin_headers, "甲"), (admin_headers, "乙"), (session_api.user_headers, "他人")]:
        response = await test_client.post(
            "/api/v1/agents/sessions",
            json={"agent_id": "default-chatbot", "title": prefix + suffix},
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 201, response.text
        created.append(response.json()["id"])
    response = await test_client.get("/api/v1/agents/sessions/search", params={"q": prefix, "limit": 1}, headers=admin_headers)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["has_more"] is True
    assert len(first["items"]) == 1
    hit = first["items"][0]
    assert hit["session"]["id"] in created[:2]
    assert hit["matched_count"] == 0 and hit["snippets"] == [] and hit["message_id"] is None
    second = (
        await test_client.get("/api/v1/agents/sessions/search", params={"q": prefix, "limit": 1, "offset": 1}, headers=admin_headers)
    ).json()
    assert second["has_more"] is False
    assert {hit["session"]["id"], second["items"][0]["session"]["id"]} == set(created[:2])
    await test_client.post(f"/api/v1/agents/sessions/{created[0]}/archive", headers=admin_headers)
    active = (await test_client.get("/api/v1/agents/sessions/search", params={"q": prefix}, headers=admin_headers)).json()
    assert [item["session"]["id"] for item in active["items"]] == [created[1]]


async def test_cooperation_depth_config_accepts_zero_and_rejects_invalid_values(session_api: SessionAPI):
    """真实配置 HTTP 持久化整数，非法更新不能覆盖原值。"""
    test_client, admin_headers = session_api.client, session_api.admin_headers
    response = await test_client.post("/api/system/config/update", json={"max_cooperation_depth": 0}, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert response.json()["max_cooperation_depth"] == 0
    assert (await test_client.get("/api/system/config", headers=admin_headers)).json()["max_cooperation_depth"] == 0
    for invalid in [-1, True, 1.5, "2", None]:
        response = await test_client.post("/api/system/config/update", json={"max_cooperation_depth": invalid}, headers=admin_headers)
        assert response.status_code == 400, response.text
        assert (await test_client.get("/api/system/config", headers=admin_headers)).json()["max_cooperation_depth"] == 0
