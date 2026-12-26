"""Assistant的 PostgreSQL 登记、并发及权限边界。"""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.services.profile import create_assistant, update_assistant
from yuxi.modules.identity.models import Department, User
from yuxi.modules.system.models import ConfigOption
from yuxi.modules.system.options import system_options
from yuxi.modules.workspace.models import Project

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.self_managed_resources,
    pytest.mark.usefixtures("enabled_assistant"),
]


@pytest_asyncio.fixture
async def registration_store(monkeypatch, tmp_path):
    """建立未登记助理的两位同部门用户，供创建、权限和项目并发场景使用。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    async with isolated_audit_store(monkeypatch) as (_, sessions):
        async with sessions() as db:
            department = Department(name="助理测试部门")
            db.add(department)
            await db.flush()
            owner = User(uid="owner", username="owner", password_hash="fixture", department_id=department.id)
            other = User(uid="other", username="other", password_hash="fixture", department_id=department.id)
            db.add_all(
                [owner, other, ConfigOption(key=system_options.key, name=system_options.name, params=system_options.params, value={})]
            )
            await db.commit()
        yield sessions, owner, other


async def test_concurrent_creation_reuses_binding_and_guards_general_management(registration_store, monkeypatch, tmp_path):
    """并发创建只产生一组持久绑定，并发编辑遵守与协作一致的取锁顺序。"""
    monkeypatch.setattr("yuxi.modules.models.providers.cache.model_cache.get_model_info", lambda _spec: None)
    sessions, owner, _ = registration_store
    async with sessions() as db:
        option = await db.scalar(select(ConfigOption).where(ConfigOption.key == system_options.key))
        option.value = {"assistant_model": "p:assistant", "default_model": "ordinary:unused"}
        await db.commit()

    async def create():
        async with sessions() as db:
            return await create_assistant(db, user=owner, name="助手", avatar="😀")

    results = await asyncio.gather(create(), create())
    assert results[0] == results[1]
    assert results[0]["assistant"]["id"] == "assistant:owner"
    assert results[0]["model_available"] is False
    async with sessions() as db:
        row = await db.get(Assistant, "owner")
        assert row is not None
        assert len((await db.scalars(select(Assistant))).all()) == 1
        agent = await db.get(Agent, row.agent_id)
        project = await db.get(Project, row.project_id)
        assert agent.slug == results[0]["assistant"]["agent_id"]
        assert project.workdir_path == "agents/assistant"
        from yuxi.modules.agents.models.sessions import Session

        main = await db.scalar(select(Session).where(Session.thread_id == row.main_thread_id))
        assert main.config_snapshot["model"] == ""
        assert (tmp_path / "shared" / "owner" / "workspace" / "agents" / "assistant").is_dir()
        operator = await db.get(User, owner.id)
        assert await AgentRepository(db).list_directory_agents(user=operator) == []
        from yuxi.modules.schedules.service import _validate_agent

        assert (await _validate_agent(agent.slug, operator, db)).id == agent.id
        managed, _ = await AgentRepository(db).lock_for_management(agent_id=agent.id, user=operator)
        assert managed.id == agent.id
        bound_agent, _ = await AgentRepository(db).lock_for_management_by_slug(slug=agent.slug, user=operator)
        assert bound_agent.id == agent.id
    # 协作创建已持有目标 Agent 键共享锁；编辑不能反向先占据主 Session。
    from yuxi.modules.agents.repositories.sessions import SessionRepository

    editor_started = asyncio.get_running_loop().create_future()

    async def edit():
        async with sessions() as db:
            editor_started.set_result(await db.scalar(text("SELECT pg_backend_pid()")))
            return await update_assistant(db, user=owner, updates={"name": "并发编辑"})

    async with sessions() as db:
        await AgentRepository(db).get_by_slug(agent.slug, for_key_share=True)
        caller_pid = await db.scalar(text("SELECT pg_backend_pid()"))
        editor = asyncio.create_task(edit())
        try:
            editor_pid = await editor_started
            for _ in range(100):
                blockers = await db.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": editor_pid})
                if caller_pid in blockers:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("编辑未等待协作方持有的 Agent 锁")
            async with asyncio.timeout(3):
                await SessionRepository(db).lock_session_by_thread_id(row.main_thread_id)
            await db.commit()
            assert (await editor)["assistant"]["name"] == "并发编辑"
        finally:
            if not editor.done():
                editor.cancel()
            await asyncio.gather(editor, return_exceptions=True)


async def test_first_assistant_and_concurrent_project_both_commit(registration_store, monkeypatch):
    """普通项目已领取目录锁时，首次助理登记仍允许项目外键确认用户。"""
    from yuxi.modules.workspace.repositories.projects import ProjectRepository
    from yuxi.modules.workspace.services.projects import create_implicit_project

    assistant_pid = asyncio.get_running_loop().create_future()
    sessions, owner, _ = registration_store

    async def assistant():
        """与普通项目并行完成首次助理登记。"""
        async with sessions() as db:
            assistant_pid.set_result(await db.scalar(text("SELECT pg_backend_pid()")))
            return await create_assistant(db, user=owner, name="助理", avatar="😀")

    add = ProjectRepository.add
    project_locked = asyncio.Event()

    async def add_when_assistant_is_waiting(repo, project):
        """普通项目取得目录锁后，等助理也申请目录锁再写项目外键。"""
        if project.directory_mode == "managed":
            project_locked.set()
            waiter = await assistant_pid
            while not await repo.db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": waiter}):
                await asyncio.sleep(0.01)
        return await add(repo, project)

    async def ordinary():
        """通过普通会话的项目创建用例完成独立事务。"""
        async with sessions() as db:
            project = await create_implicit_project(uid="owner", db=db)
            await db.commit()
            return project.id

    monkeypatch.setattr(ProjectRepository, "add", add_when_assistant_is_waiting)
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        ordinary_creation = group.create_task(ordinary())
        await project_locked.wait()
        assistant_creation = group.create_task(assistant())

    async with sessions() as db:
        binding = await db.get(Assistant, "owner")
        assert binding.main_thread_id == assistant_creation.result()["assistant"]["thread_id"]
        projects = (await db.scalars(select(Project).where(Project.uid == "owner"))).all()
        assert {(row.id, row.directory_mode) for row in projects} == {
            (ordinary_creation.result(), "managed"),
            (binding.project_id, "linked"),
        }


async def test_assistant_creation_does_not_create_schedule(registration_store):
    """创建助理只登记主会话，日报和 Dreaming 由前端建议按需创建。"""
    from yuxi.modules.schedules.service import list_scheduled_jobs

    sessions, owner, other = registration_store
    async with sessions() as db:
        await create_assistant(db, user=owner, name="助手", avatar=None)
        assert (await list_scheduled_jobs(user=owner, db=db))["jobs"] == []
        assert not (await list_scheduled_jobs(user=other, db=db))["jobs"]

    async with sessions() as db:
        await create_assistant(db, user=owner, name="重试", avatar=None)
        assert (await list_scheduled_jobs(user=owner, db=db))["jobs"] == []


async def test_web_http_owner_and_disabled_guards(registration_store, monkeypatch, tmp_path):
    """JWT 用户通过真实 HTTP 只能读取与修改自己的绑定。"""
    from fastapi import FastAPI

    from yuxi.api.errors import domain_error_handler
    from yuxi.api.routers.agents.assistant import router
    from yuxi.api.routers.agents.management import agent_router
    from yuxi.api.routers.public_v1.agents import public_agents_router
    from yuxi.modules.identity.security import AuthUtils
    from yuxi.shared.errors import DomainError

    monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", "false")
    sessions, owner, other = registration_store
    headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(owner.id), 'auth_method': 'password'})}"}
    other_headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(other.id), 'auth_method': 'password'})}"}
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(router, prefix="/api")
    app.include_router(agent_router, prefix="/api")
    app.include_router(public_agents_router, prefix="/api")
    async with serve_http(app) as client:
        url = "/api/assistant"
        long_name = "助" * 81 + "😀" * 19
        invalid_name = long_name + "长"
        rejected = await client.post(url, json={"name": invalid_name, "avatar": "😀"}, headers=headers)
        assert rejected.status_code == 422 and rejected.json()["detail"]["code"] == "assistant_name_length"
        assert not (tmp_path / "shared" / "owner" / "workspace" / "agents" / "assistant").exists()
        async with sessions() as db:
            assert await db.get(Assistant, "owner") is None
        created = await client.post(url, json={"name": long_name}, headers=headers)
        assert created.status_code == 200, created.text
        assert created.json()["assistant"]["can_manage"] is True
        assert created.json()["assistant"]["icon"] is None
        public = await client.get("/api/v1/agents/me/assistant", headers=headers)
        assert public.json()["assistant"] == {"thread_id": created.json()["assistant"]["thread_id"], "name": long_name}
        assert (await client.get(url, headers=headers)).json()["assistant"]["name"] == long_name
        slug = created.json()["assistant"]["agent_id"]
        visible = (await client.get("/api/agent", headers=headers)).json()["agents"]
        assert slug not in {item["slug"] for item in visible}
        detail = await client.get(f"/api/agent/{slug}", headers=headers)
        assert detail.status_code == 200, detail.text
        assistant_agent = detail.json()["agent"]
        assert assistant_agent["slug"] == slug
        assert assistant_agent["is_assistant"] is True
        assert "configurable_items" not in assistant_agent
        default_detail = await client.get("/api/agent/default", headers=headers)
        assert default_detail.status_code == 200, default_detail.text
        default_agent = default_detail.json()["agent"]
        assert "is_assistant" not in default_agent
        assert "model" in default_agent["configurable_items"]
        updated = await client.put(f"/api/agent/{slug}", json={"name": "普通编辑", "icon": "😀"}, headers=headers)
        assert updated.status_code == 200, updated.text
        assert (await client.get(url, headers=headers)).json()["assistant"]["name"] == "普通编辑"
        for invalid in ({"name": invalid_name, "icon": "新头像"}, {"name": "不应保存", "icon": "图" * 256}):
            dedicated = await client.patch(url, json=invalid, headers=headers)
            general = await client.put(f"/api/agent/{slug}", json=invalid, headers=headers)
            assert dedicated.status_code == general.status_code == 422, (dedicated.text, general.text)
            assert dedicated.json()["detail"] == general.json()["detail"]
        async with sessions() as db:
            binding = await db.get(Assistant, "owner")
            saved = await db.get(Agent, binding.agent_id)
            assert (saved.name, saved.icon) == ("普通编辑", "😀")
        denied = await client.put(f"/api/agent/{slug}", json={"name": "不能修改"}, headers=other_headers)
        assert denied.status_code in {403, 404}, denied.text
        assert (await client.delete(f"/api/agent/{slug}", headers=headers)).status_code == 409
        assert (await client.get(url, headers=other_headers)).json()["assistant"] is None
        assert (await client.get(url + "/settings", headers=other_headers)).status_code == 404
        settings = await client.get(url + "/settings", headers=headers)
        assert settings.status_code == 200, settings.text
        items = settings.json()["configurable_items"]
        assert {"model", "plugins", "skills", "mcps"} <= items.keys()
        assert not {"tools", "knowledges", "summary_keep_messages"} & items.keys()
        assert settings.json()["context"]["skills"] == items["skills"]["default"] == "all"
        assert (await client.patch(url, json={"icon": "  "}, headers=headers)).status_code == 422
        rejected = await client.patch(
            url, json={"config_json": {"context": {"system_prompt": "test", "summary_keep_messages": 99}}}, headers=headers
        )
        assert rejected.status_code == 422 and "summary_keep_messages" in rejected.text
        async with sessions() as db:
            row = await db.get(Assistant, "owner")
            agent = await db.get(Agent, row.agent_id)
            agent.config_json = {"context": {"system_prompt": "原有提示词", "summary_keep_messages": 17}}
            await db.commit()
        prompt = "简洁回答\n保留第二行 😀"
        changed = await client.patch(url, json={"config_json": {"context": {"system_prompt": prompt}}}, headers=headers)
        assert changed.status_code == 200 and changed.json()["assistant"]["system_prompt"] == prompt
        retired_setting = await client.patch(url, json={"heartbeat_enabled": True}, headers=headers)
        assert retired_setting.status_code == 422
        assert "heartbeat_enabled" not in changed.json()["assistant"]
        invalid_prompt = {"config_json": {"context": {"system_prompt": "前\x00后"}}}
        for response in (
            await client.patch(url, json=invalid_prompt, headers=headers),
            await client.put(f"/api/agent/{slug}", json=invalid_prompt, headers=headers),
        ):
            assert response.status_code == 422 and "空字符" in response.json()["detail"]
        # 转移定义后登记仍在。原登记用户仅读时可以看资料，不能经专用入口修改定义。
        async with sessions() as db:
            agent = await db.scalar(select(Agent).where(Agent.slug == slug))
            agent.visibility = "shared"
            agent.share_config = {"version": 2, "read_scope": {"access_level": "global"}, "manage_scope": None}
            agent.created_by = "other"
            await db.commit()
        readonly = await client.get(url, headers=headers)
        assert readonly.status_code == 200 and readonly.json()["assistant"]["can_manage"] is False
        denied_write = await client.patch(url, json={"config_json": {"context": {"system_prompt": "越权修改"}}}, headers=headers)
        assert denied_write.status_code == 403, denied_write.text
        async with sessions() as db:
            agent = await db.scalar(select(Agent).where(Agent.slug == slug))
            agent.share_config = {"version": 2, "read_scope": {"access_level": "user", "user_uids": ["other"]}, "manage_scope": None}
            await db.commit()
        assert (await client.get(url, headers=headers)).status_code == 404
        assert (await client.post(url, json={"name": "重试", "avatar": "😀"}, headers=headers)).status_code == 404
        monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "false")
        thread_id = created.json()["assistant"]["thread_id"]
        disabled = await client.get(f"/api/v1/agents/me/assistant/sessions/{thread_id}/conversation", headers=headers)
        assert disabled.status_code == 404 and disabled.json()["detail"] == "Assistant功能未启用"
        assert (await client.get(url, headers=headers)).status_code == 404
    async with sessions() as db:
        row = await db.get(Assistant, "owner")
        agent = await db.get(Agent, row.agent_id)
        assert agent.name == "普通编辑" and agent.icon == "😀" and agent.config_json["context"]["system_prompt"] == prompt
        assert agent.config_json["context"]["summary_keep_messages"] == 17
        assert await db.get(Assistant, "other") is None


async def test_input_snapshot_uses_dedicated_model_and_preserves_bound_project(registration_store, monkeypatch):
    """缺省模型首次补齐，后续输入保留会话选择，资料编辑不回写已接收输入。"""
    from yuxi.modules.agents.input_messages import build_chat_input_message
    from yuxi.modules.agents.models.inputs import AgentInput
    from yuxi.modules.agents.models.sessions import Session
    from yuxi.modules.agents.repositories.sessions import SessionRepository
    from yuxi.modules.agents.scope import ActorScope
    from yuxi.modules.agents.services.definitions import update_agent_definition
    from yuxi.modules.agents.services.inputs import accept_locked
    from yuxi.modules.agents.services.threads import archive_thread, get_session_resource, update_thread
    from yuxi.modules.assistant.runtime.graph import Assistant as AssistantBackend
    from yuxi.modules.assistant.services.profile import assistant_view
    from yuxi.modules.models.providers.cache import model_cache
    from yuxi.shared.errors import InvalidInputError, InvalidOperationError

    monkeypatch.setattr(
        model_cache, "get_model_info", lambda spec: SimpleNamespace(model_type="chat") if spec in {"p:first", "p:second"} else None
    )
    sessions, owner, _ = registration_store
    scope = ActorScope(uid=owner.uid, app_id=None)
    async with sessions() as db:
        result = await create_assistant(db, user=owner, name="助手", avatar="😀")
        thread_id = result["assistant"]["thread_id"]
        row = await db.get(Assistant, "owner")
        agent = await db.get(Agent, row.agent_id)
        session = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        assert not {"tools", "skills", "knowledges", "mcps"} & session.config_snapshot.keys()
        assert session.config_snapshot["tool_approval_mode"] == "always_trust"
        backend = AssistantBackend()
        with pytest.raises(InvalidInputError, match="配置Assistant模型"):
            await backend.initial_input_snapshot(db=db, agent_item=agent, model_spec=None, tool_approval_mode=None)
        explicit = await backend.initial_input_snapshot(db=db, agent_item=agent, model_spec="p:first", tool_approval_mode="default")
        assert explicit["model"] == "p:first" and explicit["tool_approval_mode"] == "always_trust"
        assert explicit["skills"] == explicit["knowledges"] == "all"
        assert "plugins" not in explicit  # 普通创建入口同样保留 Session 的动态缺省。
        with pytest.raises(InvalidOperationError, match="不能归档"):
            await archive_thread(db=db, scope=scope, thread_id=thread_id)

    async def accept(key, source="web", model_spec=None, tool_approval_mode=None):
        async with sessions() as db:
            session = await SessionRepository(db).lock_session_by_thread_id(thread_id)
            receipt = await accept_locked(
                db=db,
                scope=scope,
                agent_session=session,
                idempotency_key=key,
                event_type="agent.session.input.message",
                intent_hash=key,
                mode="follow_up",
                messages=[build_chat_input_message(key)],
                model_spec=model_spec,
                tool_approval_mode=tool_approval_mode,
                source=source,
                channel="web",
                external_id=None,
                origin_metadata=None,
            )
            input_id = receipt.input_id
            await db.commit()
            return input_id

    async with sessions() as db:
        option = await db.scalar(select(ConfigOption).where(ConfigOption.key == system_options.key))
        option.value = {"assistant_model": "p:first", "default_model": "ordinary:unused"}
        await db.commit()
        await update_assistant(
            db,
            user=owner,
            updates={"name": "初始名字", "config_json": {"context": {"system_prompt": "第一次"}}},
        )
        # 旧助理曾在创建时写入 default，新工作应使用当前助理策略。
        session = await SessionRepository(db).lock_session_by_thread_id(thread_id)
        session.config_snapshot = {**session.config_snapshot, "tool_approval_mode": "default"}
        await db.commit()
        detail = await get_session_resource(db=db, scope=scope, thread_id=thread_id)
        assert detail["yuxi"]["tool_approval_mode"] == "always_trust"
        assert session.config_snapshot["tool_approval_mode"] == "default"
    first = await accept("first")
    async with sessions() as db:
        option = await db.scalar(select(ConfigOption).where(ConfigOption.key == system_options.key))
        option.value = {"assistant_model": "p:second"}
        await db.commit()
        binding = await db.get(Assistant, "owner")
        await update_agent_definition(
            db,
            await db.get(Agent, binding.agent_id),
            updater=await db.scalar(select(User).where(User.uid == "owner")),
            name="更新名字",
            config_json={"context": {"system_prompt": "第二次"}},
        )
    second = await accept("second", source="cooperation")
    explicit_id = await accept("explicit", model_spec="p:first", tool_approval_mode="default")
    async with sessions() as db:
        explicit_input = await db.get(AgentInput, explicit_id)
        assert explicit_input.kind == "follow_up"
        assert explicit_input.input_payload["context_snapshot"]["model"] == "p:first"
        assert explicit_input.input_payload["context_snapshot"]["tool_approval_mode"] == "always_trust"
        first_row = await db.get(AgentInput, first)
        second_row = await db.get(AgentInput, second)
        assert first_row.kind == second_row.kind == "follow_up"
        assert first_row.input_payload["context_snapshot"]["tool_approval_mode"] == "always_trust"
        assert second_row.input_payload["context_snapshot"]["tool_approval_mode"] == "always_trust"
        assert first_row.input_payload["context_snapshot"]["skills"] == "all"
        assert first_row.input_payload["context_snapshot"]["knowledges"] == "all"
        assert first_row.input_payload["context_snapshot"]["assistant_name"] == "初始名字"
        assert second_row.input_payload["context_snapshot"]["assistant_name"] == "更新名字"
        assert (first_row.input_payload["context_snapshot"]["model"], first_row.input_payload["context_snapshot"]["system_prompt"]) == (
            "p:first",
            "第一次",
        )
        assert (
            second_row.input_payload["context_snapshot"]["model"],
            second_row.input_payload["context_snapshot"]["system_prompt"],
        ) == ("p:first", "第二次")
    async with sessions() as db:
        await update_thread(
            db=db,
            scope=scope,
            thread_id=thread_id,
            model_spec="p:second",
            tool_approval_mode="default",
        )
        session = await SessionRepository(db).get_session_by_thread_id(thread_id)
        assert session.config_snapshot["tool_approval_mode"] == "always_trust"
        option = await db.scalar(select(ConfigOption).where(ConfigOption.key == system_options.key))
        option.value = {"assistant_model": "missing:model"}
        await db.commit()
        assert (await assistant_view(db, "owner"))["model_available"] is True
        await update_assistant(db, user=owner, updates={"config_json": {"context": {"skills": []}}})
    configured_id = await accept("configured")
    async with sessions() as db:
        configured = await db.get(AgentInput, configured_id)
        assert configured.input_payload["context_snapshot"]["model"] == "p:second"
        assert configured.input_payload["context_snapshot"]["skills"] == []
        assert (await db.get(AgentInput, first)).input_payload["context_snapshot"]["skills"] == "all"
        assert configured.input_payload["context_snapshot"]["tool_approval_mode"] == "always_trust"
        current = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        assert current.project_id == row.project_id
        assert current.config_snapshot["model"] == "p:second"
        assert "plugins" not in current.config_snapshot
        assert len((await db.scalars(select(AgentInput))).all()) == 4


async def test_renaming_keeps_independent_thread_title_and_inflight_snapshots(registration_store, monkeypatch):
    """独立会话的新任务用当前助理名，旧回执、原 Run、追加及标题保持不变。"""
    from unittest.mock import AsyncMock

    from yuxi.modules.agents.input_messages import build_chat_input_message
    from yuxi.modules.agents.models.inputs import AgentInput
    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.repositories.sessions import SessionRepository
    from yuxi.modules.agents.scope import ActorScope
    from yuxi.modules.agents.services import inputs, scheduler
    from yuxi.modules.models.providers.cache import model_cache

    monkeypatch.setattr(model_cache, "get_model_info", lambda _: SimpleNamespace(model_type="chat"))
    monkeypatch.setattr(scheduler, "deliver", AsyncMock(return_value=True))
    sessions, owner, _ = registration_store
    common = dict(scope=ActorScope(uid=owner.uid, app_id=None), thread_id="independent")
    async with sessions() as db:
        profile = (await create_assistant(db, user=owner, name="初始名字", avatar="😀"))["assistant"]
        created = await inputs.create_thread(
            db=db,
            **common,
            agent_slug=profile["agent_id"],
            title="差旅报销",
            model_spec="fixture:assistant",
            idempotency_key="create-independent",
            messages=[build_chat_input_message("查收据")],
        )

    async def submit(key, mode="follow_up"):
        async with sessions() as db:
            receipt = await inputs.accept_message(db=db, **common, idempotency_key=key, mode=mode, messages=[build_chat_input_message(key)])
            return receipt["input_id"]

    queued = await submit("改名前排队")
    async with sessions() as db:
        await update_assistant(db, user=owner, updates={"name": "更新名字"})
    assert await submit("改名前排队") == queued
    steered = await submit("接着查明细", mode="steer")
    following = await submit("新任务")
    async with sessions() as db:
        first = await db.get(AgentInput, created["input_id"])
        run = await db.get(AgentRun, first.consumed_run_id)
        for item in (first, run, await db.get(AgentInput, queued), await db.get(AgentInput, steered)):
            assert item.input_payload["context_snapshot"]["assistant_name"] == "初始名字"
        assert (await db.get(AgentInput, following)).input_payload["context_snapshot"]["assistant_name"] == "更新名字"
        assert (await SessionRepository(db).get_session_by_thread_id("independent")).title == "差旅报销"


@pytest.mark.parametrize("access_level", ["full", "agents"])
async def test_assistant_session_uses_normal_key_and_user_permissions(registration_store, monkeypatch, access_level):
    """本人 Key 可访问既有会话；部署关闭后仍可读取和取消已接收工作。"""
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from yuxi.api.errors import domain_error_handler
    from yuxi.api.routers.public_v1.agents import public_agents_router
    from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.models.sessions import Session
    from yuxi.modules.agents.models.turns import AgentTurn
    from yuxi.modules.agents.runtime import agent_backends
    from yuxi.modules.agents.services import inputs
    from yuxi.modules.identity.security import AuthUtils
    from yuxi.modules.identity.services.api_keys import create_api_key
    from yuxi.modules.models.providers.cache import model_cache
    from yuxi.shared.errors import DomainError

    monkeypatch.setattr(
        model_cache, "get_model_info", lambda spec: SimpleNamespace(model_type="chat") if spec == "fixture:assistant" else None
    )
    # 留在已接收、尚未派发的窗口，以便验证关闭能力后的重放与取消。
    monkeypatch.setattr(inputs, "dispatch_next_input", AsyncMock())
    sessions, user, other = registration_store
    async with sessions() as db:
        option = await db.scalar(select(ConfigOption).where(ConfigOption.key == system_options.key))
        option.value = {"assistant_model": "fixture:assistant"}
        key = await create_api_key(db, actor=user, request_id="personal-assistant", name="fixture", access_level=access_level)
        secret = key["secret"]
        other_jwt = AuthUtils.create_access_token({"sub": str(other.id), "auth_method": "password"})
        jwt = AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})
        await db.commit()
        result = await create_assistant(db, user=user, name="受限助理", avatar="/icons/assistant/blue.svg")
        thread_id = result["assistant"]["thread_id"]
        slug = result["assistant"]["agent_id"]
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(public_agents_router, prefix="/api")
    path = f"/api/v1/agents/sessions/{thread_id}"
    async with serve_http(app) as client:
        web = {"Authorization": f"Bearer {jwt}"}
        key = {"Authorization": f"Bearer {secret}"}
        input_message = {"role": "user", "content": [{"type": "input_text", "text": "测试输入"}]}
        message = {"events": [{"type": "agent.session.input.message", "input": [input_message]}]}
        accepted = await client.post(path + "/events", json=message, headers={**key, "Idempotency-Key": "known-key"})
        assert accepted.status_code == 202, accepted.text
        input_id = accepted.json()["input_id"]
        assert (await client.get(path, headers=web)).status_code == 200
        assert (await client.get(path + "/receipt", params={"idempotency_key": "known-key"}, headers=web)).status_code == 200
        for suffix in ("", "/queue", "/receipt?idempotency_key=known-key"):
            response = await client.get(path + suffix, headers=key)
            assert response.status_code == 200, response.text
        assert (await client.get(path + "/inputs/missing", headers=key)).status_code == 404
        assert (await client.get(path, headers={"Authorization": f"Bearer {other_jwt}"})).status_code == 404
        assert (await client.get("/api/v1/agents/sessions", params={"agent_id": slug}, headers=key)).json()["data"] == []
        assert (await client.get("/api/v1/agents/sessions/search", params={"q": "受限助理"}, headers=key)).json()["items"] == []
        response = await client.post(path, json={"yuxi": {"title": "允许本人修改标题"}}, headers=key)
        assert response.status_code == 200, response.text
        async with sessions() as db:
            session = await db.scalar(select(Session).where(Session.thread_id == thread_id))
            session.queue_paused = True
            await db.commit()
        monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "false")
        monkeypatch.delitem(agent_backends.AGENT_BACKENDS, "Assistant")
        rejected = await client.post(path + "/events", json=message, headers={**key, "Idempotency-Key": "new-key"})
        assert rejected.status_code == 404 and "未启用" in rejected.text, rejected.text
        assert (await client.get(path, headers=key)).json()["yuxi"]["queue_paused"] is True
        replay = await client.post(path + "/events", json=message, headers={**key, "Idempotency-Key": "known-key"})
        assert replay.status_code == 202 and replay.json() == accepted.json()
        async with sessions() as db:
            assert await db.scalar(select(Session.queue_paused).where(Session.thread_id == thread_id)) is True
            assert (await db.get(AgentInput, input_id)).status == "pending"
        cancelled = await client.post(
            path + "/events",
            json={"events": [{"type": "yuxi.session.input.cancel_input", "input_id": input_id}]},
            headers={**key, "Idempotency-Key": "cancel-existing"},
        )
        assert cancelled.status_code == 202, cancelled.text
    async with sessions() as db:
        session = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        assert session.title == "允许本人修改标题"
        [item] = list(await db.scalars(select(AgentInput)))
        assert (item.id, item.status) == (input_id, "cancelled")
        assert set(await db.scalars(select(AgentInputReceipt.idempotency_key))) == {"known-key", "cancel-existing"}
        assert list(await db.scalars(select(AgentTurn.id))) == []
        assert list(await db.scalars(select(AgentRun.id))) == []
        assert await db.get(Assistant, user.uid) is not None


async def test_renamed_assistant_is_current_source_of_archived_task(registration_store, monkeypatch):
    """旧委派的来源跟随助理资料，新建对话入口显示当前任务标题。"""
    import json

    from fastapi import FastAPI

    from yuxi.api.routers.agents.session_links import router
    from yuxi.api.routers.public_v1.agents import public_agents_router
    from yuxi.modules.agents.models.inputs import AgentInput
    from yuxi.modules.agents.models.messages import Message
    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.models.sessions import Session
    from yuxi.modules.agents.models.turns import AgentTurn
    from yuxi.modules.identity.security import AuthUtils

    sessions, owner, _ = registration_store
    async with sessions() as db:
        profile = (await create_assistant(db, user=owner, name="旧名", avatar=None))["assistant"]
        main_id = profile["thread_id"]
        main = await db.scalar(select(Session).where(Session.thread_id == main_id))
        db.add(AgentTurn(id="source-turn", thread_id=main_id, uid=owner.uid, status="completed"))
        await db.flush()
        db.add(
            AgentRun(
                id="source-run",
                execution_seq=1,
                thread_id=main_id,
                runtime_scope_id=main_id,
                uid=owner.uid,
                agent_slug=main.agent_id,
                session_record_id=main.id,
                turn_id="source-turn",
                status="completed",
                run_type="chat",
                input_payload={"context_snapshot": main.config_snapshot},
            )
        )
        await db.flush()
        db.add(
            Session(
                thread_id="task",
                uid=owner.uid,
                project_id=main.project_id,
                agent_id="task-agent",
                title="任务",
                status="archived",
                created_by_run_id="source-run",
            )
        )
        await db.flush()
        # 同一助理定义也能有普通对话。工具回执引用其他 APP 的会话时不能借用其标题。
        db.add(Session(thread_id="independent", uid=owner.uid, project_id=main.project_id, agent_id=main.agent_id, title="独立对话"))
        db.add(
            Session(
                thread_id="other-app",
                uid=owner.uid,
                project_id=main.project_id,
                agent_id="task-agent",
                app_id="app",
                title="不可见",
                created_by_run_id="source-run",
            )
        )
        for key, output in [
            ("task", {"title": "原题"}),
            ("other-app", {"title": "工具标题"}),
            ("legacy", {"name": "历史名称"}),
        ]:
            published = {
                "type": "function_call_output",
                "status": "completed",
                "call_id": key,
                "output": json.dumps({"session_id": key, **output}),
            }
            db.add(
                Message(
                    session_record_id=main.id,
                    role="tool",
                    content="",
                    message_type="tool_audit",
                    execution_status="completed",
                    operation_id=key,
                    run_id="source-run",
                    turn_id="source-turn",
                    extra_metadata={"tool_name": "create_session", "public_items": {"output": published}},
                )
            )
        db.add(
            AgentInput(
                id="task-input",
                thread_id="task",
                uid=owner.uid,
                agent_slug="task-agent",
                kind="follow_up",
                source="cooperation",
                messages=[],
                origin_metadata={"created_by_run_id": "source-run"},
            )
        )
        await db.commit()
        await update_assistant(db, user=owner, updates={"name": "新名"})

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.include_router(public_agents_router, prefix="/api")
    headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(owner.id), 'auth_method': 'password'})}"}
    async with serve_http(app) as client:
        path = "/api/agent/threads"
        result = await client.get(f"{path}/task/input-origins", params={"input_ids": "task-input"}, headers=headers)
        assert result.status_code == 200, result.text
        origin = result.json()["origins"]["task-input"]
        page = await client.get(f"/api/v1/agents/me/assistant/sessions/{main_id}/conversation", headers=headers)
        assert page.status_code == 200, page.text
        assert {item["session"]["id"]: item["session"]["name"] for item in page.json()["data"]} == {
            "task": "任务",
            "other-app": "工具标题",
            "legacy": "历史名称",
        }
        assert origin["label"] == "新名"
        assert origin["target"]["name"] == "新名"
        assert origin["target"]["session_id"] == main_id
        assert origin["target"]["run_id"] == "source-run"
        summary = await client.get(f"/api/v1/agents/sessions/{main_id}/cooperation", headers=headers)
        assert summary.status_code == 200, summary.text
        assert summary.json()["sessions"][0]["name"] == "新名"
        assert "is_assistant_main" not in summary.json()["sessions"][0]
        # 功能关闭后仍须识别原主会话，不能回退到普通阅读器展示执行轨迹。
        monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "false")
        independent = (await client.get(f"{path}/independent/navigation", headers=headers)).json()
        main = (await client.get(f"{path}/{main_id}/navigation", headers=headers)).json()
        assert independent["name"] == "独立对话" and independent["is_assistant_main"] is False
        assert main["name"] == "新名" and main["is_assistant_main"] is True
        assert (await client.get(f"{path}/task/navigation", headers=headers)).json()["name"] == "任务"
