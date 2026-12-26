"""Assistant和普通会话的协作范围隔离。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.definitions import DEFAULT_AGENT_SLUG, AgentRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.cooperation import SessionCooperationService
from yuxi.modules.agents.services.threads import list_session_page, search_threads
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.assistant.services.delegation_reports import DelegationOptions
from yuxi.modules.assistant.services.handoff import AssistantHandoff
from yuxi.modules.assistant.services.profile import create_assistant
from yuxi.modules.identity.models import User
from yuxi.modules.system.models import ConfigOption
from yuxi.modules.system.options import system_options
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.repositories.projects import ProjectRepository
from yuxi.shared.errors import InvalidInputError

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.self_managed_resources,
    pytest.mark.usefixtures("enabled_assistant"),
]


async def test_cooperation_uses_normal_scope_and_hides_assistant_from_lists(monkeypatch, tmp_path):
    """助理沿用普通用户与 APP 范围，已知会话可双向通讯，列表隐藏助理。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    schema, admin, engine, manager = await create_isolated_manager("assistant_cooperation")
    try:
        await create_business_tables(manager)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add(ConfigOption(key=system_options.key, name=system_options.name, params=system_options.params, value={}))
            db.add(User(uid="person", username="person", password_hash="fixture"))
            await db.commit()
            result = await create_assistant(db, user=SimpleNamespace(uid="person"), name="助手", avatar="😀")
            assistant = await SessionRepository(db).get_session_by_thread_id(result["assistant"]["thread_id"])
            ordinary = await SessionRepository(db).add_session(
                uid="person", agent_id="ordinary", thread_id="regular", project_id=assistant.project_id, config_snapshot={}
            )
            repo = CooperationRepository(db)
            assert await repo.active_thread(ordinary, assistant.thread_id) is assistant
            assert await repo.active_thread(assistant, ordinary.thread_id) is ordinary
            for caller in (assistant, ordinary):
                assert [row[0].thread_id for row in await repo.directory(caller, all_projects=True)] == [ordinary.thread_id]
            outsider = Session(thread_id="outsider", uid="another-user", app_id=None)
            other_app = Session(thread_id="other-app", uid="person", app_id="other-app")
            assert await repo.active_thread(outsider, assistant.thread_id) is None
            assert await repo.active_thread(other_app, assistant.thread_id) is None
            scope = ActorScope(uid="person", app_id=None)
            page, _ = await list_session_page(db=db, scope=scope, agent_slug=assistant.agent_id, after=None, limit=20, order="desc")
            assert page == []
            assert (await search_threads(db=db, scope=scope, query="助手", agent_slug=assistant.agent_id))["items"] == []
            candidates = await ProjectRepository(db).list_history_candidates("person")
            assert assistant.thread_id not in {row.thread_id for row, _ in candidates}
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def test_assistant_delegation_uses_selected_agent_and_replays_one_input(monkeypatch, tmp_path):
    """显式目标只读取目标配置，重放长工具调用键时复用同一 Input。"""
    from datetime import timedelta

    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.services.cooperation import get_cooperation_summary
    from yuxi.shared.datetime import utc_now

    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("yuxi.modules.agents.services.cooperation.dispatch_next_input", AsyncMock())
    monkeypatch.setattr(
        "yuxi.modules.agents.services.input_config.model_cache.get_model_info",
        lambda spec: SimpleNamespace(model_type="chat") if spec == "test:chat" else None,
    )
    schema, admin, engine, manager = await create_isolated_manager("assistant_child")
    try:
        await create_business_tables(manager)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add(
                ConfigOption(
                    key=system_options.key,
                    name=system_options.name,
                    params=system_options.params,
                    value={"assistant_model": "test:chat"},
                )
            )
            await db.execute(
                text(
                    "INSERT INTO users(username,uid,password_hash,role,login_failed_count,is_deleted) "
                    "VALUES ('person','person','hash','user',0,0)"
                )
            )
            await db.commit()
            result = await create_assistant(db, user=SimpleNamespace(uid="person"), name="助手", avatar="😀")
            main_id = result["assistant"]["thread_id"]
            root = await db.scalar(select(Session).where(Session.thread_id == main_id))
            assert root.tree_root_thread_id == root.thread_id and root.parent_thread_id is None
            root.config_snapshot = {**root.config_snapshot, "system_prompt": "ASSISTANT_PRIVATE_CONFIG"}
            user = await db.scalar(select(User).where(User.uid == "person"))
            target_agent = await AgentRepository(db).create(
                name="执行任务", backend_id="ChatbotAgent", slug="task-agent", created_by="person", creator=user
            )
            # 管理员可以清空描述，后续委派不应重新同步预设字段。
            target_agent.description = ""
            target_agent.config_json = {"context": {"system_prompt": "TARGET_AGENT_CONFIG", "model": "test:chat"}}
            target_agent_id = target_agent.slug
            turn = AgentTurn(id="parent-turn", thread_id=main_id, uid="person", status="running")
            db.add(turn)
            await db.flush()
            run = AgentRun(
                id="parent-run",
                execution_seq=1,
                thread_id=main_id,
                runtime_scope_id=main_id,
                agent_slug=root.agent_id,
                uid="person",
                turn_id=turn.id,
                session_record_id=root.id,
                input_payload={"context_snapshot": root.config_snapshot},
                status="running",
                run_type="chat",
                worker_id="probe-worker",
                lease_expires_at=utc_now() + timedelta(minutes=5),
            )
            db.add(run)
            await db.flush()
            turn.current_run_id = run.id
            await db.commit()
        async with sessions() as db:
            service = SessionCooperationService(db, run_id="parent-run", uid="person", worker_id="probe-worker")
            with pytest.raises(ValueError, match="Agent 不存在或无权限运行"):
                await service.create_task(name="missing", description="缺少默认定义", call_id="missing")
            with pytest.raises(InvalidInputError, match="只能新派或接续普通 Agent"):
                await service.create_task(name="invalid", description="不会派给另一个助理", call_id="invalid", agent_id=root.agent_id)
            assert await db.scalar(select(func.count()).select_from(Session)) == 1
            assert await db.scalar(select(func.count()).select_from(Project)) == 1
            assert await db.scalar(select(func.count()).select_from(AgentInput)) == 0
            call_id = "g" * 128
            good = await service.create_task(
                name="good",
                description="执行子任务",
                call_id=call_id,
                agent_id=target_agent_id,
                delegation=DelegationOptions(report_policy="all"),
            )
            child = await db.scalar(select(Session).where(Session.thread_id == good["session_id"]))
            assert child.parent_thread_id is None and child.tree_root_thread_id == child.thread_id
            assert child.agent_id == target_agent_id and child.project_id != root.project_id
            assert child.config_snapshot["system_prompt"] == "TARGET_AGENT_CONFIG"
            assert child.config_snapshot["tool_approval_mode"] == "default"
            task_input = await db.get(AgentInput, good["input_id"])
            assert task_input.messages == [
                {"role": "user", "content": [{"type": "text", "text": "执行子任务"}], "metadata": {"cooperation_sender_thread_id": main_id}}
            ]
            assert task_input.input_payload["context_snapshot"]["system_prompt"] == "TARGET_AGENT_CONFIG"
            assert task_input.input_payload["context_snapshot"]["tool_approval_mode"] == "default"
            child.title = "委派关键字"
            child.is_pinned = True
            db.add(AgentTurn(id="turn-completed", thread_id=child.thread_id, uid="person", status="completed"))
            await db.commit()
            summary = await get_cooperation_summary(db=db, scope=ActorScope(uid="person", app_id=None), thread_id=main_id)
            projection = {item["name"]: item["turn_status"] for item in summary["sessions"]}
            assert projection == {root.title or "主会话": "running"}
            from yuxi.modules.assistant.services.profile import assistant_task_summary

            tasks = await assistant_task_summary(db, uid="person")
            assert {item["name"]: item["turn_status"] for item in tasks["sessions"]} == {"委派关键字": "completed"}
            replay = await service.create_task(
                name="good",
                description="执行子任务",
                call_id=call_id,
                agent_id=target_agent_id,
                delegation=DelegationOptions(report_policy="all"),
            )
            assert replay["input_id"] == good["input_id"]
            assert replay["report_wakeup_id"] == good["report_wakeup_id"]
            async with sessions() as check:
                stored_inputs = await check.scalars(select(AgentInput.id).where(AgentInput.thread_id == good["session_id"]))
                assert list(stored_inputs) == [good["input_id"]]
                receipt = (await check.scalars(select(AgentInputReceipt).where(AgentInputReceipt.thread_id == good["session_id"]))).one()
                assert receipt.input_id == good["input_id"]
                report = await check.get(SessionWakeup, good["report_wakeup_id"])
                assert report.thread_id == main_id and report.target_input_id == receipt.input_id
                persisted = await AgentRepository(check).get_by_slug(target_agent_id)
                assert persisted.description == ""
            scope = ActorScope(uid="person", app_id=None)
            page, _ = await list_session_page(db=db, scope=scope, agent_slug=None, after=None, limit=20, order="desc", is_pinned=True)
            assert [item["id"] for item in page] == [good["session_id"]]
            results = await search_threads(db=db, scope=scope, query="委派关键字")
            assert [item["session"]["id"] for item in results["items"]] == [good["session_id"]]

            # 助理仍可选择默认普通执行者，也能向原普通委派接续有依据的修正。
            default = await AgentRepository(db).create(
                name="默认执行者", backend_id="ChatbotAgent", slug=DEFAULT_AGENT_SLUG, created_by="person", creator=user
            )
            default.config_json = {"context": {"model": "test:chat"}}
            await db.commit()
            default_task = await service.create_task(name="default", description="默认普通任务", call_id="default")
            assert (await SessionRepository(db).get_session_by_thread_id(default_task["session_id"])).agent_id == DEFAULT_AGENT_SLUG
            continuation = {
                "thread_id": good["session_id"],
                "content": "核对用户修正",
                "mode": "follow_up",
                "call_id": "continue",
                "delegation": DelegationOptions(handoff=AssistantHandoff(prior_input_id=good["input_id"], acceptance="回读实际结果")),
            }
            continued = await service.send_message(**continuation)
            assert continued == await service.send_message(**continuation)
            assert continued["thread_id"] == good["session_id"] and continued["input_id"] != good["input_id"]

            # 普通 Agent 仍可创建独立顶层会话。
            (tmp_path / "shared" / "person" / "workspace" / "regular").mkdir()
            user = await db.scalar(select(User).where(User.uid == "person"))
            agent = await AgentRepository(db).create(
                name="普通", backend_id="ChatbotAgent", slug="regular", created_by="person", creator=user
            )
            db.add(
                Project(id="ordinary-project", uid="person", selection_status="implicit", workdir_path="regular", directory_mode="linked")
            )
            await db.flush()
            ordinary = await SessionRepository(db).add_session(
                uid="person",
                agent_id=agent.slug,
                thread_id="ordinary-main",
                project_id="ordinary-project",
                config_snapshot={**root.config_snapshot, "model": "test:chat", "tool_approval_mode": "always_trust"},
            )
            ordinary_turn = AgentTurn(id="ordinary-turn", thread_id=ordinary.thread_id, uid="person", status="running")
            db.add(ordinary_turn)
            await db.flush()
            ordinary_run = AgentRun(
                id="ordinary-run",
                execution_seq=2,
                thread_id=ordinary.thread_id,
                runtime_scope_id=ordinary.thread_id,
                agent_slug=ordinary.agent_id,
                uid="person",
                turn_id=ordinary_turn.id,
                session_record_id=ordinary.id,
                input_payload={"context_snapshot": ordinary.config_snapshot},
                status="running",
                run_type="chat",
                worker_id="probe-worker",
                lease_expires_at=utc_now() + timedelta(minutes=5),
            )
            db.add(ordinary_run)
            await db.flush()
            ordinary_turn.current_run_id = ordinary_run.id
            await db.commit()
            ordinary_service = SessionCooperationService(db, run_id="ordinary-run", uid="person", worker_id="probe-worker")
            independent = await ordinary_service.create_session(
                title="independent", description="普通独立任务", call_id="normal", mode="root"
            )
            independent_session = await db.scalar(select(Session).where(Session.thread_id == independent["thread_id"]))
            assert independent_session.parent_thread_id is None
            assert independent_session.tree_root_thread_id == independent_session.thread_id

            # 已授权目标按普通契约创建，Backend 类型不构成额外禁令。
            personal = await ordinary_service.create_task(
                name="assistant-target", description="显式目标任务", call_id="assistant-target", agent_id=root.agent_id
            )
            target = await db.scalar(select(Session).where(Session.thread_id == personal["session_id"]))
            task_input = await db.get(AgentInput, personal["input_id"])
            assert target.agent_id == root.agent_id and target.parent_thread_id is None
            assert target.project_id != ordinary.project_id
            assert task_input.kind == "follow_up"
            assert task_input.input_payload["context_snapshot"]["model"] == "test:chat"
            assert task_input.input_payload["context_snapshot"]["tool_approval_mode"] == "always_trust"
            with pytest.raises(InvalidInputError, match="只能新派或接续普通 Agent"):
                await service.send_message(thread_id=target.thread_id, content="不要继续助理会话", call_id="deny", mode="follow_up")
            assert (await service.get_result(input_id=personal["input_id"]))["input_id"] == personal["input_id"]
    finally:
        await drop_isolated_schema(schema, admin, engine)
