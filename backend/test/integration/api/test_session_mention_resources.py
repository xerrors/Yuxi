"""资源提及目录在真实 HTTP 与 PostgreSQL 上遵循会话快照及当前权限。"""

import asyncio
import hashlib

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.agents.management import agent_router
from yuxi.api.routers.agents.mentions import mention_router
from yuxi.api.routers.public_v1.agents import public_agents_router
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.runtime import agent_backends
from yuxi.modules.agents.runtime.agent_backends.chatbot.context import ChatBotContext
from yuxi.modules.agents.runtime.context import normalize_agent_context_config
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.mentions import list_session_mention_resources
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.extensions.plugins import registry
from yuxi.modules.extensions.plugins.base import YuxiPlugin
from yuxi.modules.extensions.plugins.knowledge.plugin import KnowledgePlugin
from yuxi.modules.extensions.skills.models import Skill
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.workspace.models import Project
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]


async def test_resource_mentions_use_session_selection_and_current_visibility(monkeypatch, enabled_assistant):
    """定义编辑不改变旧会话选择；私有、停用、错误绑定及越权身份都不可读取。"""
    monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", "true")
    knowledge_bases = [
        {"kb_id": "snapshot-kb", "name": "会话知识库", "description": ""},
        {"kb_id": "new-kb", "name": "新定义知识库", "description": ""},
    ]
    knowledge_stalled = False
    resume_knowledge = asyncio.Event()

    async def visible_knowledge_bases(uid):
        assert uid == "mention-owner"
        if knowledge_stalled:
            assert manager.async_engine.pool.checkedout() == 0, "等待 Knowledge MCP 前应归还会话查询占用的连接"
            await resume_knowledge.wait()
        return knowledge_bases

    monkeypatch.setattr("yuxi.modules.knowledge.mcp.client.list_knowledge_bases", visible_knowledge_bases)
    current_config = {"context": {"plugins": ["new-plugin"], "skills": ["new-skill"], "knowledges": ["new-kb"]}}
    plugin_ids = ("snapshot-plugin", "new-plugin", "private-plugin", "disabled-plugin", "other-bound-plugin")
    plugins = tuple(
        type(
            plugin_id,
            (YuxiPlugin,),
            {
                "__doc__": "当前场景的部署插件声明。",
                "plugin_id": plugin_id,
                "name": f"名称 {plugin_id}",
                "description": f"描述 {plugin_id}",
                "entry_skill": plugin_id,
                "skills": (plugin_id,),
            },
        )
        for plugin_id in plugin_ids
    )
    monkeypatch.setattr(registry, "get_plugins", lambda: (*plugins, KnowledgePlugin))
    async with isolated_audit_store(monkeypatch) as (manager, sessions):
        async with sessions() as db:
            department = Department(name="插件提及测试")
            db.add(department)
            await db.flush()
            owner = User(uid="mention-owner", username="mention-owner", password_hash="fixture", department_id=department.id)
            other = User(uid="mention-other", username="mention-other", password_hash="fixture", department_id=department.id)
            db.add_all([owner, other])
            await db.flush()
            owner_headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(owner.id), 'auth_method': 'password'})}"}
            other_headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(other.id), 'auth_method': 'password'})}"}
            token = "yxkey_plugin_mentions_fixture"
            db.add(
                APIKey(
                    key_hash=hashlib.sha256(token.encode()).hexdigest(),
                    key_prefix=token[:16],
                    name="插件目录测试",
                    access_level="full",
                    user_id=owner.id,
                    department_id=department.id,
                    created_by=owner.uid,
                )
            )
            share_config = {"version": 2, "read_scope": {"access_level": "global"}, "manage_scope": None}
            agents = [
                Agent(
                    slug=slug,
                    name=slug,
                    backend_id="ChatbotAgent",
                    created_by=owner.uid,
                    visibility="private",
                    share_config=share_config,
                    config_json=current_config,
                )
                for slug in ("mention-target", "mention-other-agent")
            ]
            agents[1].config_json = {"context": {"plugins": ["new-plugin", "knowledge-base"]}}
            db.add_all(agents)
            project = Project(
                id="mention-project", uid=owner.uid, selection_status="implicit", workdir_path="test/mention", directory_mode="managed"
            )
            db.add(project)
            await db.flush()
            for plugin_id in (*plugin_ids, "knowledge-base"):
                private = plugin_id == "private-plugin"
                bound_agent_id = None
                if plugin_id == "snapshot-plugin":
                    bound_agent_id = agents[0].id
                elif plugin_id == "other-bound-plugin":
                    bound_agent_id = agents[1].id
                db.add(
                    Skill(
                        slug=plugin_id,
                        name=plugin_id,
                        description=plugin_id,
                        source_type="upload",
                        dir_path=f"shared/{plugin_id}",
                        enabled=plugin_id != "disabled-plugin",
                        created_by=other.uid if private else owner.uid,
                        bound_agent_id=bound_agent_id,
                        share_config=(
                            {"version": 2, "read_scope": {"access_level": "user", "user_uids": [other.uid]}, "manage_scope": None}
                            if private
                            else share_config
                        ),
                    )
                )
            for slug in ("snapshot-skill", "new-skill", "private-skill"):
                db.add(
                    Skill(
                        slug=slug,
                        name=slug,
                        description="",
                        source_type="upload",
                        dir_path=f"shared/{slug}",
                        enabled=True,
                        created_by=other.uid if slug == "private-skill" else owner.uid,
                        share_config=(
                            {"version": 2, "read_scope": {"access_level": "user", "user_uids": [other.uid]}, "manage_scope": None}
                            if slug == "private-skill"
                            else share_config
                        ),
                    )
                )
            snapshot = {
                "plugins": ["snapshot-plugin", "private-plugin", "disabled-plugin", "other-bound-plugin", "removed-plugin"],
                "skills": ["snapshot-skill", "private-skill"],
                "knowledges": ["snapshot-kb", "private-kb"],
            }
            for thread_id, app_id, status, config in (
                ("mention-thread", None, "active", snapshot),
                ("mention-app-thread", "external-app", "active", snapshot),
                ("mention-deleted-thread", None, "deleted", snapshot),
                ("mention-knowledge-thread", None, "active", {"plugins": ["new-plugin", "knowledge-base"], "skills": [], "knowledges": []}),
                ("mention-empty-thread", None, "active", {"plugins": [], "skills": [], "knowledges": []}),
                ("mention-legacy-thread", None, "active", {"skills": [], "mcps": []}),
                ("mention-broken-thread", None, "active", None),
            ):
                db.add(
                    Session(
                        thread_id=thread_id,
                        uid=owner.uid,
                        app_id=app_id,
                        project_id=project.id,
                        agent_id=agents[0].slug,
                        status=status,
                        config_snapshot=config,
                    )
                )
            await db.commit()
        app = FastAPI()
        app.add_exception_handler(DomainError, domain_error_handler)
        app.include_router(mention_router, prefix="/api")
        app.include_router(agent_router, prefix="/api")
        app.include_router(public_agents_router, prefix="/api")
        path = "/api/mention/resources"
        empty_directory = {"plugins": [], "skills": [], "knowledges": []}
        async with serve_http(app) as client:
            response = await client.get(path, params={"thread_id": "mention-thread"}, headers=owner_headers)
            assert response.status_code == 200, response.text
            assert response.json() == {
                "plugins": [{"key": "snapshot-plugin", "name": "名称 snapshot-plugin", "description": "描述 snapshot-plugin"}],
                "skills": [{"key": "snapshot-skill", "name": "snapshot-skill", "description": ""}],
                "knowledges": [{"key": "snapshot-kb", "name": "会话知识库", "description": ""}],
            }

            monkeypatch.setattr("yuxi.modules.agents.services.mentions.KNOWLEDGE_MENTION_TIMEOUT_SECONDS", 0.02)
            knowledge_stalled = True
            try:
                async with asyncio.timeout(2):
                    partial = await client.get(path, params={"thread_id": "mention-thread"}, headers=owner_headers)
            finally:
                knowledge_stalled = False
                resume_knowledge.set()
            assert partial.status_code == 200 and partial.json() == {**response.json(), "knowledges": []}

            for enabled, expected in (("false", ["new-plugin"]), ("true", ["new-plugin", "knowledge-base"])):
                monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", enabled)
                candidates = await client.get(path, params={"thread_id": "mention-knowledge-thread"}, headers=owner_headers)
                assert candidates.status_code == 200, candidates.text
                assert [item["key"] for item in candidates.json()["plugins"]] == expected
                config_path = "/api/agent/mention-other-agent"
                detail = await client.get(config_path, headers=owner_headers)
                assert detail.status_code == 200, detail.text
                options = detail.json()["agent"]["configurable_items"]["plugins"]["options"]
                assert ("knowledge-base" in {option["key"] for option in options}) == (enabled == "true")
                if enabled == "false":
                    # 新增关闭的插件会被拒绝，保存其他可用选择仍保留定义中原有的知识库。
                    patch = {"config_json": {"context": {"plugins": ["knowledge-base"]}}}
                    rejected = await client.put("/api/agent/mention-target", headers=owner_headers, json=patch)
                    assert rejected.status_code == 422 and "无权新增智能体资源 plugins: knowledge-base" in rejected.text
                    patch = {"config_json": {"context": {"plugins": ["new-plugin"]}}}
                    kept = await client.put(config_path, headers=owner_headers, json=patch)
                    assert kept.status_code == 200, kept.text
                async with sessions() as db:
                    definition = await db.get(Agent, agents[1].id)
                    assert definition.config_json["context"]["plugins"] == ["new-plugin", "knowledge-base"]
                    saved = await db.scalar(select(Session).where(Session.thread_id == "mention-knowledge-thread"))
                    assert saved.config_snapshot["plugins"] == ["new-plugin", "knowledge-base"]
                    runtime = await normalize_agent_context_config(
                        saved.config_snapshot, db=db, user=owner, context_schema=ChatBotContext, agent_id=agents[0].id
                    )
                    assert runtime["plugins"] == expected

            empty = await client.get(path, params={"thread_id": "mention-empty-thread"}, headers=owner_headers)
            assert empty.status_code == 200 and empty.json() == empty_directory
            legacy = await client.get(path, params={"thread_id": "mention-legacy-thread"}, headers=owner_headers)
            assert legacy.status_code == 200 and legacy.json() == {
                **empty_directory,
                "knowledges": [
                    {"key": "snapshot-kb", "name": "会话知识库", "description": ""},
                    {"key": "new-kb", "name": "新定义知识库", "description": ""},
                ],
            }
            for thread_id in ("mention-app-thread", "mention-deleted-thread", "missing-thread"):
                denied = await client.get(path, params={"thread_id": thread_id}, headers=owner_headers)
                assert denied.status_code == 404 and denied.json()["detail"] == "Thread 不存在"
            denied = await client.get(path, params={"thread_id": "mention-thread"}, headers=other_headers)
            assert denied.status_code == 404 and denied.json()["detail"] == "Thread 不存在"
            key_denied = await client.get(path, params={"thread_id": "mention-thread"}, headers={"Authorization": f"Bearer {token}"})
            assert key_denied.status_code == 403
            assert (await client.get(path, params={"thread_id": "mention-thread"})).status_code == 401
            assert (await client.get(path, headers=owner_headers)).status_code == 422

            # 当前入口权限变化必须立即收窄目录，旧快照与定义均保持原值。
            async with sessions() as db:
                entries = await db.scalars(select(Skill).where(Skill.slug.in_(("snapshot-plugin", "snapshot-skill"))))
                for entry in entries:
                    entry.enabled = False
                await db.commit()
            knowledge_bases.pop(0)
            unavailable = await client.get(path, params={"thread_id": "mention-thread"}, headers=owner_headers)
            assert unavailable.status_code == 200 and unavailable.json() == empty_directory
            async with sessions() as db:
                saved = await db.scalar(select(Session).where(Session.thread_id == "mention-thread"))
                agent = await db.scalar(select(Agent).where(Agent.slug == "mention-target"))
                assert saved.config_snapshot == snapshot
                assert agent.config_json == current_config
                agent.created_by = other.uid
                await db.commit()
            revoked = await client.get(path, params={"thread_id": "mention-thread"}, headers=owner_headers)
            assert revoked.status_code == 404 and revoked.json()["detail"] == "智能体不存在或无权限访问"
            async with sessions() as db:
                agent = await db.scalar(select(Agent).where(Agent.slug == "mention-target"))
                agent.created_by = owner.uid
                await db.commit()
                with pytest.raises(ValueError, match="Session 缺少配置快照"):
                    await list_session_mention_resources(
                        db=db, scope=ActorScope(uid=owner.uid, app_id=None), thread_id="mention-broken-thread", user=owner
                    )
            broken = await client.get(path, params={"thread_id": "mention-broken-thread"}, headers=owner_headers)
            assert broken.status_code == 500

            # 助理主会话缺省选择部署插件；候选仍排除停用、私有及绑定其他 Agent 的入口。
            async with sessions() as db:
                assistant = await db.scalar(select(Agent).where(Agent.slug == "mention-other-agent"))
                assistant.backend_id = "Assistant"
                assistant.config_json = {"context": {}}
                db.add(
                    Session(thread_id="assistant-thread", uid=owner.uid, project_id=project.id, agent_id=assistant.slug, config_snapshot={})
                )
                await db.flush()
                db.add(Assistant(uid=owner.uid, agent_id=assistant.id, project_id=project.id, main_thread_id="assistant-thread"))
                await db.commit()
            monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", "false")
            params = {"thread_id": "assistant-thread"}
            available = await client.get(path, params=params, headers=owner_headers)
            assert available.status_code == 200, available.text
            assert [item["key"] for item in available.json()["plugins"]] == ["new-plugin", "other-bound-plugin"]
            assert [item["key"] for item in available.json()["skills"]] == ["new-skill"]

            async with sessions() as db:
                assistant = await db.get(Agent, assistant.id)
                assistant.config_json = {"context": {"plugins": ["other-bound-plugin", "private-plugin", "knowledge-base"]}}
                await db.commit()
            configured = await client.get(path, params=params, headers=owner_headers)
            assert [item["key"] for item in configured.json()["plugins"]] == ["other-bound-plugin"]

            async with sessions() as db:
                thread = await db.scalar(select(Session).where(Session.thread_id == "assistant-thread"))
                thread.config_snapshot = {"plugins": [], "skills": []}
                db.add(Message(session_record_id=thread.id, role="user", content="关闭助理前的历史消息"))
                await db.commit()
            disabled = await client.get(path, params=params, headers=owner_headers)
            assert disabled.json() == empty_directory

            # 停用后的部署不再注册 Assistant；保留历史会话与普通智能体的可用目录。
            monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", "true")
            monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "false")
            monkeypatch.delitem(agent_backends.AGENT_BACKENDS, "Assistant")
            unavailable = await client.get(path, params=params, headers=owner_headers)
            assert unavailable.status_code == 404 and unavailable.json()["detail"] == "智能体后端 Assistant 不存在"
            ordinary = await client.get(path, params={"thread_id": "mention-legacy-thread"}, headers=owner_headers)
            assert ordinary.status_code == 200 and [item["key"] for item in ordinary.json()["knowledges"]] == ["new-kb"]
            history = await client.get("/api/v1/agents/sessions/assistant-thread/items", headers=owner_headers)
            assert history.status_code == 200
            assert history.json()["data"][0]["content"] == [{"type": "input_text", "text": "关闭助理前的历史消息"}]
