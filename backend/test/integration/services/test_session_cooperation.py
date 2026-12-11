"""真实 PostgreSQL 验证统一 Session 的队列、树范围和并发领取。"""

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from agent_run_test_helpers import cleanup_agent_run_threads, create_agent_run
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from yuxi.infrastructure.postgres.checkpointer import get_langgraph_checkpointer
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.models.cooperation import CooperationEvent, CooperationRuntime
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.definitions import DEFAULT_SHARE_CONFIG
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.runtime.agent_backends.chatbot.state import ChatBotState
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.cooperation import SessionCooperationService, recover_cooperation_wait
from yuxi.modules.agents.state_projection import build_pending_interrupt_payload
from yuxi.modules.agents.services.inputs import accept_message
from yuxi.modules.agents.services.run_lifecycle import complete_run_runtime_cleanup, settle_run
from yuxi.modules.agents.services.scheduler import dispatch_next_input
from yuxi.modules.agents.services.threads import cancel_input, promote_input
from yuxi.modules.extensions.plugins.cooperation.tools import wait
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture()
async def tree(monkeypatch, tmp_path):
    """每个用例建立独立用户和树，从数据库回读输出与范围。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    load_models()
    engine = create_async_engine(os.environ["POSTGRES_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction():
        async with factory() as db:
            async with db.begin():
                yield db

    monkeypatch.setattr(pg_manager, "get_async_session_context", transaction)
    monkeypatch.setattr(
        "yuxi.modules.agents.services.input_config.model_cache.get_model_info",
        lambda spec: SimpleNamespace(model_type="chat"),
    )
    monkeypatch.setattr(
        "yuxi.modules.agents.services.input_config.system_options",
        SimpleNamespace(get=AsyncMock(return_value={"default_model": "test:mock"})),
    )
    monkeypatch.setattr("yuxi.modules.agents.services.cooperation.deliver", AsyncMock())
    monkeypatch.setattr("yuxi.modules.agents.services.scheduler.deliver", AsyncMock())
    run_id, thread_id, _message_id = await create_agent_run(
        factory,
        prefix="cooperation",
        message_content="PRIVATE_ROOT_HISTORY",
        input_payload={
            "context_snapshot": {
                "model": "test:mock",
                "tool_approval_mode": "always_trust",
                "tools": [],
                "system_prompt": "CONFIG",
            },
        },
        status="pending",
    )
    async with transaction() as db:
        root = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        run = await db.get(AgentRun, run_id)
        root.config_snapshot = dict(run.input_payload["context_snapshot"])
        agent_slug = f"cooperation-{thread_id[-12:]}"
        root.agent_id = run.agent_slug = agent_slug
        db.add(
            Agent(
                slug=agent_slug,
                name="统一测试配置",
                backend_id="ChatbotAgent",
                visibility="private",
                created_by=root.uid,
                share_config=DEFAULT_SHARE_CONFIG,
                config_json={"context": {"tools": []}},
            )
        )
        _, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="root-worker", lease_seconds=120)
        assert acquired
        uid = root.uid
        project = await db.get(Project, root.project_id)
        (user_workspace_dir(uid) / project.workdir_path).mkdir(parents=True)
    try:
        yield factory, run_id, thread_id, uid
    finally:
        async with factory() as db:
            thread_ids = list((await db.scalars(select(Session.thread_id).where(Session.uid == uid))).all())
        try:
            await cleanup_agent_run_threads(factory, thread_ids)
            async with factory() as db:
                await db.execute(delete(Agent).where(Agent.slug.like(f"{agent_slug}-%")))
                await db.commit()
        finally:
            await engine.dispose()


async def child(tree, name="reviewer", call_id="create-reviewer"):
    """通过真实输入主链路创建成员。"""
    factory, run_id, _, uid = tree
    async with factory() as db:
        return await SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker").create_session(
            name=name, description=f"EXPLICIT_{name}", call_id=call_id
        )


@pytest.fixture
def cooperation_depth_two(monkeypatch):
    """递归场景显式允许第二层，避免依赖系统默认值或共享配置。"""
    monkeypatch.setattr(
        "yuxi.modules.agents.services.cooperation.system_options",
        SimpleNamespace(get=AsyncMock(return_value={"max_cooperation_depth": 2})),
    )


async def test_creation_is_idempotent_and_context_is_independent(tree):
    factory, _, root_id, _ = tree
    created = await child(tree)
    replay = await child(tree)
    assert created == replay
    async with factory() as db:
        member = await db.scalar(select(Session).where(Session.thread_id == created["session_id"]))
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        assert member.tree_root_thread_id == root_id and member.parent_thread_id == root_id
        assert member.project_id == root.project_id and member.agent_id == root.agent_id
        run = await db.get(AgentRun, created["run_id"])
        assert run.run_type == "chat" and run.runtime_scope_id == root_id
        assert run.input_payload["context_snapshot"]["model"] == "test:mock"
        messages = list((await db.scalars(select(Message).where(Message.session_record_id == member.id))).all())
        assert [message.content for message in messages] == ["EXPLICIT_reviewer"]
        assert "PRIVATE_ROOT_HISTORY" not in str(run.input_payload)
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == member.thread_id)) == 1
    with pytest.raises(ValueError, match="名称"):
        await child(tree, name="other", call_id="create-reviewer")


@pytest.mark.parametrize("name", ["../bbb"])
async def test_creation_rejects_paths_without_persisting_children(tree, name):
    """直接调用服务也不能用路径名称生成子会话或输入。"""
    factory, _, root_id, _ = tree
    async with factory() as db:
        before_inputs = await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == root_id))
    with pytest.raises(ValueError, match="name"):
        await child(tree, name=name)
    async with factory() as db:
        members = list((await db.scalars(select(Session).where(Session.tree_root_thread_id == root_id))).all())
        assert [member.thread_id for member in members] == [root_id]
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == root_id)) == before_inputs


async def test_lost_worker_publishes_failure_to_waiting_member(tree):
    """失联子 Run 的终态必须进入持久 mailbox，使协作等待可恢复。"""

    from yuxi.modules.agents.services.leases import reconcile_expired_run_leases

    factory, run_id, _, uid = tree
    member = await child(tree)
    async with factory() as db:
        _, acquired = await AgentRunRepository(db).mark_running(member["run_id"], worker_id="lost-worker", lease_seconds=120)
        assert acquired
        run = await db.get(AgentRun, member["run_id"])
        run.lease_expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()
    assert member["run_id"] in await reconcile_expired_run_leases()
    async with factory() as db:
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        result = await service.wait(target=None, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
        assert result["reason"] == "results_ready"
        assert [(item["input_id"], item["status"]) for item in result["results"]] == [(member["input_id"], "failed")]
        assert any(
            event.kind == "turn_status" and event.turn_id == member["turn_id"] and event.payload["status"] == "failed"
            for event in await service.read_incoming_events(after=0)
        )
        assert (await db.get(AgentTurn, member["turn_id"])).status == "failed"


async def interrupt_waits(db, tree, targets):
    """为每个目标登记独立等待工具，保存父轮次的真实等待点。"""
    _, run_id, _, uid = tree
    run = await db.get(AgentRun, run_id)
    service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
    waits = []
    for index, target in enumerate(targets):
        wait = await service.wait(
            target=target["session_id"] if target else None,
            reported_result_keys=[],
            after_cursor=0,
            timeout_seconds=300,
        )
        assert wait.pop("kind") == "cooperation"
        waits.append({"interrupt_id": f"wait-{index}", **wait})
    await settle_run(
        db=db,
        run=run,
        worker_id="root-worker",
        status="interrupted",
        token_usage=None,
        waitpoint={"kind": "cooperation", "run_id": run_id, "waits": waits},
        error_type="cooperation_waiting",
    )
    return run.turn_id


async def test_wait_deadline_returns_unfinished_target(tree, monkeypatch):
    """截止时间到了，工具返回目标现状并保留未完成状态。"""
    factory, _, _, _ = tree
    target = await child(tree)
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [target])
    after_deadline = utc_now() + timedelta(seconds=301)
    monkeypatch.setattr("yuxi.modules.agents.services.cooperation.utc_now", lambda: after_deadline)
    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        run = await db.get(AgentRun, turn.current_run_id)
        result = (await db.get(Message, run.input_message_id)).extra_metadata["resume"]["wait-0"]
        assert result["reason"] == "timeout"
        assert set(result) == {"reason", "results"}
        assert [(item["input_id"], item["terminal"]) for item in result["results"]] == [(target["input_id"], False)]


async def test_default_wait_reports_unseen_direct_dispatches_across_runs_and_roots(tree):
    """首个新终态返回，同时带上其他执行和排队任务；已报告任务与自派工作不再等待。"""
    factory, _, root_id, uid = tree
    first = await child(tree)
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [None])
    await complete_member(factory, first, "首个结果")
    await recover_cooperation_wait(turn_id)

    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        resumed_run_id = turn.current_run_id
        _, acquired = await AgentRunRepository(db).mark_running(resumed_run_id, worker_id="resume-worker", lease_seconds=120)
        assert acquired
        service = SessionCooperationService(db, run_id=resumed_run_id, uid=uid, worker_id="resume-worker")
        second = await service.create_session(name="other-root", description="跨树任务", call_id="other-root", mode="root")
        queued = await service.submit_input(target=second["session_id"], description="等待队头执行", call_id="queued")
        self_input = await service.submit_input(target=root_id, description="当前轮结束后执行", call_id="self-input")
        assert not self_input["turn_id"] and not queued["turn_id"]

        first_report = await service.wait(target=None, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
        assert first_report["reason"] == "results_ready"
        assert [(item["input_id"], item["terminal"]) for item in first_report["results"]] == [
            (first["input_id"], True),
            (second["input_id"], False),
            (queued["input_id"], False),
        ]
        assert first_report["results"][0]["output"] == "首个结果"
        assert await service.get_result(turn_id=first["turn_id"]) == first_report["results"][0]
        assert await service.get_result(input_id=queued["input_id"]) == first_report["results"][2]
        reported = [f"turn:{first['turn_id']}"]
        next_wait = await service.wait(target=None, reported_result_keys=reported, after_cursor=0, timeout_seconds=300)
        assert next_wait["kind"] == "cooperation"
        await cancel_input(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=second["session_id"],
            input_id=queued["input_id"],
            idempotency_key="cancel-queued",
        )
        cancelled = await service.wait(target=None, reported_result_keys=reported, after_cursor=0, timeout_seconds=300)
        assert cancelled["reason"] == "results_ready"
        assert [(item["input_id"], item["turn_id"], item["status"]) for item in cancelled["results"] if item["terminal"]] == [
            (queued["input_id"], None, "cancelled")
        ]
        reported.append(f"input:{queued['input_id']}")
        remaining = await service.wait(target=None, reported_result_keys=reported, after_cursor=0, timeout_seconds=300)
        assert remaining["kind"] == "cooperation"


async def test_duplicate_default_wait_delivers_result_once_in_postgresql_checkpoint(tree):
    """实际工具批只交付一次终态，重建图后同一 Turn 不再报告。"""
    factory, run_id, root_id, uid = tree
    member = await child(tree)
    await complete_member(factory, member, "报告一次")
    async with factory() as db:
        turn_id = (await db.get(AgentRun, run_id)).turn_id

    context = SimpleNamespace(uid=uid, run_id=run_id, turn_id=turn_id, worker_id="root-worker", _cooperation_config_snapshot=None)
    config = {"configurable": {"thread_id": root_id}}
    pg_manager.initialize()
    saver = get_langgraph_checkpointer(pg_manager)
    builder = StateGraph(ChatBotState)
    builder.add_node("tools", ToolNode([wait]))
    builder.add_edge(START, "tools")
    builder.add_edge("tools", END)
    try:
        first = AIMessage(content="", tool_calls=[{"name": "wait", "id": call_id, "args": {}} for call_id in ("first", "duplicate")])
        await builder.compile(checkpointer=saver).ainvoke({"messages": [first]}, config=config, context=context)

        graph = builder.compile(checkpointer=get_langgraph_checkpointer(pg_manager))
        snapshot = (await graph.aget_state(config)).values
        assert snapshot["reported_cooperation_results"] == {"turn_id": turn_id, "result_keys": [f"turn:{member['turn_id']}"]}
        replies = {msg.tool_call_id: msg for msg in snapshot["messages"] if isinstance(msg, ToolMessage)}
        assert replies["duplicate"].status == "error"
        assert json.loads(replies["first"].content)["results"][0]["output"] == "报告一次"

        next_call = AIMessage(content="", tool_calls=[{"name": "wait", "id": "next", "args": {}}])
        state = await graph.ainvoke({"messages": [next_call]}, config=config, context=context)
        result = json.loads(state["messages"][-1].content)
        assert result["reason"] == "nothing_to_wait_for" and result["results"] == []
    finally:
        await saver.adelete_thread(root_id)
        await pg_manager.close()


async def test_target_wait_freezes_an_independent_turn_and_does_not_take_its_messages(tree):
    """同主体独立会话可观察，目标收信不唤醒观察方，换轮后仍返回原结果。"""
    factory, run_id, root_id, uid = tree
    target_id = str(uuid.uuid4())
    async with factory.begin() as db:
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        db.add(
            Session(thread_id=target_id, uid=uid, project_id=root.project_id, agent_id=root.agent_id, config_snapshot=root.config_snapshot)
        )
    async with factory() as db:
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        idle = await service.wait(target=target_id, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
        assert idle["reason"] == "nothing_to_wait_for" and idle["session_id"] == target_id
        own_wait = await service.wait(target=None, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
        assert own_wait["reason"] == "nothing_to_wait_for"
        with pytest.raises(ValueError, match="自身"):
            await service.wait(target=root_id, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
        receipt = await accept_message(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=target_id,
            idempotency_key="independent-input",
            mode="follow_up",
            messages=[build_chat_input_message("独立工作")],
        )
        input_row = await db.get(AgentInput, receipt["input_id"])
        target = {"session_id": target_id, "turn_id": input_row.turn_id, "run_id": input_row.consumed_run_id}
        assert target["run_id"] and not (input_row.origin_metadata or {}).get("created_by_run_id")
        unrelated = await service.wait(target=None, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
        assert unrelated["reason"] == "nothing_to_wait_for"
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [target])
        current = await db.get(AgentTurn, turn_id)
        assert current.waitpoint["waits"][0]["target_turn_id"] == target["turn_id"]

    async with factory() as db:
        queued = await accept_message(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=target_id,
            idempotency_key="next-independent-input",
            mode="follow_up",
            messages=[build_chat_input_message("下一轮工作")],
        )
        sender = await db.scalar(select(Session).where(Session.thread_id == root_id))
        recipient = await db.scalar(select(Session).where(Session.thread_id == target_id))
        await CooperationRepository(db).append(sender=sender, recipient=recipient, key="only-target", kind="message", content="发给目标")
        await db.commit()
    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"
        agent_slug = await db.scalar(select(Session.agent_id).where(Session.thread_id == target_id))

    await complete_member(factory, target, "只返回原轮的结果")
    await dispatch_next_input(uid=uid, agent_slug=agent_slug, thread_id=target_id)
    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        new_turn = (await db.get(AgentInput, queued["input_id"])).turn_id
        assert new_turn and new_turn != target["turn_id"]
        resumed = await db.get(AgentRun, (await db.get(AgentTurn, turn_id)).current_run_id)
        result = (await db.get(Message, resumed.input_message_id)).extra_metadata["resume"]["wait-0"]
        assert result["reason"] == "results_ready"
        [item] = result["results"]
        assert (item["session_id"], item["turn_id"], item["output"]) == (target_id, target["turn_id"], "只返回原轮的结果")


async def test_target_wait_marks_inputs_steered_into_reported_turn(tree):
    """定向等待报告的是目标 Turn，默认等待不会再报告并入该轮的派发。"""
    factory, run_id, root_id, uid = tree
    target = await child(tree)
    async with factory() as db:
        turn_id = (await db.get(AgentRun, run_id)).turn_id
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        dispatched = await service.submit_input(target=target["session_id"], description="并入该轮", call_id="steer-task")
        assert not dispatched["turn_id"]
        await promote_input(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=target["session_id"],
            input_id=dispatched["input_id"],
            idempotency_key="promote-target-input",
        )

    context = SimpleNamespace(uid=uid, run_id=run_id, turn_id=turn_id, worker_id="root-worker", _cooperation_config_snapshot=None)
    config = {"configurable": {"thread_id": root_id}}
    pg_manager.initialize()
    saver = get_langgraph_checkpointer(pg_manager)
    builder = StateGraph(ChatBotState)
    builder.add_node("tools", ToolNode([wait]))
    builder.add_edge(START, "tools")
    builder.add_edge("tools", END)
    graph = builder.compile(checkpointer=saver)
    try:
        call = AIMessage(content="", tool_calls=[{"name": "wait", "id": "target", "args": {"target": target["session_id"]}}])
        result = await graph.ainvoke({"messages": [call]}, config=config, context=context)
        waiting = build_pending_interrupt_payload(list(result["__interrupt__"]), root_id)
        async with factory.begin() as db:
            await settle_run(
                db=db,
                run=await db.get(AgentRun, run_id),
                worker_id="root-worker",
                status="interrupted",
                token_usage=None,
                waitpoint={"kind": "cooperation", "run_id": run_id, "waits": waiting["waits"]},
                error_type="cooperation_waiting",
            )
            previous, acquired = await AgentRunRepository(db).mark_running(target["run_id"], worker_id="target-worker", lease_seconds=120)
            assert acquired
            yielded = await settle_run(db=db, run=previous, worker_id="target-worker", status="completed", token_usage=None)
            assert yielded.status == "yielded" and yielded.next_run_id
            merged = await db.get(AgentInput, dispatched["input_id"])
            assert (merged.kind, merged.turn_id, merged.consumed_run_id) == ("steer", target["turn_id"], yielded.next_run_id)

        await complete_member(factory, {"run_id": yielded.next_run_id}, "含转引导的原轮结果")
        await recover_cooperation_wait(turn_id)
        async with factory.begin() as db:
            resumed = await db.get(AgentRun, (await db.get(AgentTurn, turn_id)).current_run_id)
            _, acquired = await AgentRunRepository(db).mark_running(resumed.id, worker_id="root-worker", lease_seconds=120)
            assert acquired
            response = (await db.get(Message, resumed.input_message_id)).extra_metadata["resume"]
            context.run_id = resumed.id
        state = await graph.ainvoke(Command(resume=response), config=config, context=context)
        [reported] = json.loads(state["messages"][-1].content)["results"]
        assert reported["input_id"] == target["input_id"] and reported["turn_id"] == target["turn_id"]
        assert reported["output"] == "含转引导的原轮结果"

        follow_up = AIMessage(content="", tool_calls=[{"name": "wait", "id": "all", "args": {}}])
        state = await graph.ainvoke({"messages": [follow_up]}, config=config, context=context)
        result = json.loads(state["messages"][-1].content)
        assert result["reason"] == "nothing_to_wait_for" and result["results"] == []
    finally:
        await saver.adelete_thread(root_id)
        await pg_manager.close()


async def test_target_wait_rejects_other_user_and_app(tree):
    """指定目标的会话寻址必须服从当前用户和 APP。"""
    factory, run_id, root_id, uid = tree
    foreign_run_id, foreign_thread, _ = await create_agent_run(factory, prefix="wait-foreign", message_content="私有内容", input_payload={})
    try:
        other_app_thread = str(uuid.uuid4())
        async with factory.begin() as db:
            root = await db.scalar(select(Session).where(Session.thread_id == root_id))
            db.add(Session(thread_id=other_app_thread, uid=uid, app_id="other-app", project_id=root.project_id, agent_id=root.agent_id))

        async with factory() as db:
            service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
            for target in (foreign_thread, other_app_thread):
                with pytest.raises(ValueError, match="目标 Session 不存在或不属于"):
                    await service.wait(target=target, reported_result_keys=[], after_cursor=0, timeout_seconds=300)
            foreign_run = await db.get(AgentRun, foreign_run_id)
            with pytest.raises(ValueError, match="任务不存在或不属于"):
                await service.get_result(turn_id=foreign_run.turn_id)
    finally:
        await cleanup_agent_run_threads(factory, [foreign_thread])


async def test_direct_message_resumes_original_waits_and_preserves_mailbox_order(tree):
    """状态积压不触发恢复，显式消息结束同一轮的全部协作等待。"""
    factory, run_id, root_id, uid = tree
    first = await child(tree)
    second = await child(tree, name="second", call_id="create-second")
    children = [first, second]
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, children)
        db.add_all(
            CooperationEvent(
                tree_root_thread_id=root_id,
                sender_thread_id=first["session_id"],
                recipient_thread_id=root_id,
                kind="turn_status",
                payload={"status": "running"},
                idempotency_key=f"status-backlog:{index}",
            )
            for index in range(105)
        )

    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"
        _, acquired = await AgentRunRepository(db).mark_running(first["run_id"], worker_id="child-worker", lease_seconds=120)
        assert acquired
        service = SessionCooperationService(db, run_id=first["run_id"], uid=uid, worker_id="child-worker")
        message = await service.send_message(target=root_id, content="需要确认范围", call_id="ask-root")

    async with factory() as db:
        resumed_run_id = (await db.get(AgentTurn, turn_id)).current_run_id
        assert resumed_run_id != run_id
    # 重扫不得新增恢复 Run。真实消息正文由模型前收件箱提供。
    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        assert turn.current_run_id == resumed_run_id
        resume = await db.get(AgentRun, resumed_run_id)
        assert turn.status == "running" and turn.waitpoint is None
        assert resume.run_type == "resume" and resume.resume_from_run_id == run_id
        assert await db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.turn_id == turn_id)) == 2
        payload = (await db.get(Message, resume.input_message_id)).extra_metadata["resume"]
        assert set(payload) == {"wait-0", "wait-1"}
        for index, member in enumerate(children):
            result = payload[f"wait-{index}"]
            assert result["reason"] == "session_message"
            assert [(item["input_id"], item["terminal"]) for item in result["results"]] == [(member["input_id"], False)]
        assert "需要确认范围" not in str(payload)

        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        repo = CooperationRepository(db)
        events = await repo.mailbox(root)
        assert len(events) == 107 and [event.id for event in events] == sorted(event.id for event in events)
        assert events[-1].id == message["message_id"] and events[-1].content == "需要确认范围"
        assert not await repo.mailbox(root, after=events[-1].id)


async def test_committed_tree_stop_blocks_wakeup_before_member_cancellation(tree):
    """停止意图已经提交但成员还没取消时，未读消息也不能领取等待点。"""
    factory, run_id, root_id, _ = tree
    member = await child(tree)
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [member])
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        sender = await db.scalar(select(Session).where(Session.thread_id == member["session_id"]))
        await CooperationRepository(db).append(sender=sender, recipient=root, key="pending-mail", kind="message", content="请继续")
        await db.merge(CooperationRuntime(tree_root_thread_id=root_id, stopped=True))

    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        assert turn.status == "waiting" and turn.current_run_id == run_id
        assert await db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.turn_id == turn_id)) == 1


async def test_promoted_follow_up_wakes_wait_without_consuming_other_queued_input(tree):
    """两条普通消息保持排队；转引导只唤醒并消费选中的输入。"""
    factory, run_id, root_id, uid = tree
    target = await child(tree)
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [target])

    scope = ActorScope(uid=uid, app_id=None)
    async with factory() as db:
        queued = []
        for text in ("留在队列", "现在处理"):
            receipt = await accept_message(
                db=db,
                scope=scope,
                thread_id=root_id,
                idempotency_key=f"queue-{len(queued)}",
                mode="follow_up",
                messages=[build_chat_input_message(text)],
            )
            queued.append(receipt["input_id"])
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"
        options = {"scope": scope, "thread_id": root_id, "input_id": queued[1], "idempotency_key": "promote-wait-input"}
        promoted = await promote_input(db=db, **options)
        assert await promote_input(db=db, **options) == promoted

    async with factory() as db:
        assert (await db.get(AgentInput, queued[0])).status == "pending"
        wake_input = await db.get(AgentInput, queued[1])
        assert wake_input.kind == "steer" and wake_input.status == "consumed" and wake_input.turn_id == turn_id
        resumed = await db.get(AgentRun, wake_input.consumed_run_id)
        assert resumed.status == "pending" and resumed.resume_from_run_id == run_id
        assert (await db.get(AgentTurn, turn_id)).current_run_id == resumed.id
        payload = (await db.get(Message, resumed.input_message_id)).extra_metadata["resume"]["wait-0"]
        assert payload["reason"] == "user_message" and "现在处理" not in str(payload)
        [message] = await AgentInputRepository(db).list_messages(wake_input.id)
        assert (message.role, message.content, message.run_id) == ("user", "现在处理", resumed.id)


async def test_durable_tree_and_run_binding_reject_wrong_owner(tree):
    """绕过服务直接写入错误树归属和 runtime，数据库必须拒绝。"""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    factory, run_id, root_id, _ = tree
    member = await child(tree)
    async with factory() as db:
        with pytest.raises(IntegrityError, match="fk_agent_runs_session_runtime_scope"):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE agent_runs SET runtime_scope_id=:child WHERE id=:run"),
                    {"child": member["session_id"], "run": run_id},
                )
        with pytest.raises(IntegrityError, match="fk_sessions_tree_owner|fk_sessions_project_uid"):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE sessions SET uid='other-owner' WHERE thread_id=:thread"),
                    {"thread": member["session_id"]},
                )
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        assert root.thread_id == root.tree_root_thread_id


async def complete_member(factory, member, content):
    """持久化精确输出，供跨轮任务观察断言使用。"""
    from yuxi.modules.agents.repositories.turn import AgentTurnRepository

    async with factory() as db:
        repo = AgentRunRepository(db)
        run, acquired = await repo.mark_running(member["run_id"], worker_id="result-worker", lease_seconds=120)
        assert acquired
        output = Message(
            session_record_id=run.session_record_id,
            role="assistant",
            content=content,
            message_type="text",
            turn_id=run.turn_id,
            run_id=run.id,
        )
        db.add(output)
        await db.flush()
        run.output_message_id = output.id
        await repo.set_terminal_status(run.id, status="completed", worker_id="result-worker")
        run.runtime_cleanup_pending = False
        await AgentTurnRepository(db).set_terminal(await db.get(AgentTurn, run.turn_id), status="completed", result_run_id=run.id)
        await db.commit()


@pytest.mark.parametrize("lock_owner", ["dispatch", "configuration", "continue", "run_owner", "run_terminal", "turn"])
async def test_message_foreign_keys_do_not_deadlock_session_writers(tree, monkeypatch, lock_owner):
    """树通知与会话写入并发时，外键键共享锁不得形成反向等待。"""
    from sqlalchemy import text

    from yuxi.modules.agents.repositories.turn import AgentTurnRepository
    from yuxi.modules.agents.services.cooperation import control_tree

    factory, run_id, root_id, uid = tree
    async with factory() as db:
        run = await db.get(AgentRun, run_id)
        await AgentRunRepository(db).set_terminal_status(run_id, status="failed", worker_id="root-worker")
        await AgentTurnRepository(db).set_terminal(await db.get(AgentTurn, run.turn_id), status="failed")
        await db.commit()
    await complete_run_runtime_cleanup(run)
    monkeypatch.setattr("yuxi.modules.agents.services.scheduler.dispatch_next_input", AsyncMock())
    locked = asyncio.Event()
    tree_lock = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
    key = {"key": f"cooperation:{root_id}"}

    async def writer():
        """在真实行锁已领取后申请树锁，固定竞争顺序。"""
        async with factory() as db:
            repo = SessionRepository(db)
            if lock_owner == "continue":
                original = db.scalars

                async def scalars(statement, *args, **kwargs):
                    """只观察整树控制实际完成的行锁查询。"""
                    result = await original(statement, *args, **kwargs)
                    if statement._for_update_arg is not None:
                        locked.set()
                    return result

                monkeypatch.setattr(db, "scalars", scalars)
                await control_tree(
                    db=db,
                    scope=ActorScope(uid=uid, app_id=None),
                    thread_id=root_id,
                    idempotency_key=str(uuid.uuid4()),
                    stopped=False,
                )
            else:
                if lock_owner == "dispatch":
                    await repo.lock_session_by_thread_id(root_id)
                elif lock_owner == "configuration":
                    root = await repo.lock_session_by_thread_id(root_id)
                    root.config_snapshot = {**root.config_snapshot, "system_prompt": "UPDATED"}
                    await db.flush()
                elif lock_owner == "run_owner":
                    await AgentRunRepository(db).lock_run_for_user(run_id, uid)
                elif lock_owner == "run_terminal":
                    await AgentRunRepository(db)._lock_run(run_id)
                else:
                    run = await db.get(AgentRun, run_id)
                    await AgentTurnRepository(db).get_for_scope(
                        turn_id=run.turn_id, thread_id=root_id, uid=uid, app_id=None, for_update=True
                    )
                locked.set()
                await db.execute(tree_lock, key)
                await db.commit()

    async with factory() as db:
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        await db.execute(tree_lock, key)
        task = asyncio.create_task(writer())
        try:
            await asyncio.wait_for(locked.wait(), 3)
            await CooperationRepository(db).append(
                sender=root,
                recipient=root,
                key=f"lock-{lock_owner}",
                kind="message",
                content="available",
                run_id=run_id,
                turn_id=run.turn_id,
            )
            await db.commit()
            await asyncio.wait_for(task, 3)
        finally:
            await db.rollback()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with factory() as db:
        assert await db.scalar(select(CooperationEvent.id).where(CooperationEvent.idempotency_key == f"lock-{lock_owner}"))


async def test_expired_lease_failure_does_not_block_other_runs(tree, monkeypatch):
    """单条失联收敛失败后，另一条 Run 的失败终态仍持久化。"""

    from yuxi.modules.agents.services.leases import reconcile_expired_run_leases

    factory, _, _, _ = tree
    bad = await child(tree, name="bad-lease", call_id="bad-lease")
    good = await child(tree, name="good-lease", call_id="good-lease")
    async with factory() as db:
        for member in (bad, good):
            run, acquired = await AgentRunRepository(db).mark_running(member["run_id"], worker_id="expired", lease_seconds=120)
            assert acquired
            run.lease_expires_at = utc_now() - timedelta(seconds=2)
        await db.commit()
    original = AgentRunRepository.reconcile_expired_lease

    async def reconcile(repo, run_id, **kwargs):
        """只注入一个记录的恢复故障。"""
        if run_id == bad["run_id"]:
            raise RuntimeError("single record failure")
        return await original(repo, run_id, **kwargs)

    monkeypatch.setattr(AgentRunRepository, "reconcile_expired_lease", reconcile)
    with pytest.raises(RuntimeError, match="失联执行恢复失败：1"):
        await reconcile_expired_run_leases()
    async with factory() as db:
        assert (await db.get(AgentRun, bad["run_id"])).status == "running"
        assert (await db.get(AgentRun, good["run_id"])).status == "failed"
        assert (await db.get(AgentTurn, good["turn_id"])).status == "failed"


async def _define_target_agent(tree, *, suffix="target", visibility="private", owner=None, shared_uid=None):
    """建立提示词、工具与模型均不同的独立配置，由树 fixture 清理。"""
    factory, run_id, _, uid = tree
    async with factory() as db:
        run = await db.get(AgentRun, run_id)
        slug = f"{run.agent_slug}-{suffix}"
        db.add(
            Agent(
                slug=slug,
                name="独立核验角色",
                description="核验并交付证据",
                backend_id="ChatbotAgent",
                visibility=visibility,
                created_by=owner or uid,
                share_config={
                    "version": 2,
                    "read_scope": {"access_level": "user", "department_ids": [], "user_uids": [shared_uid or uid]},
                    "manage_scope": None,
                },
                config_json={
                    "context": {
                        "system_prompt": "TARGET_CONFIG",
                        "tools": ["ask_user_question"],
                        "model": "test:target",
                    }
                },
            )
        )
        await db.commit()
    return slug


async def _wait_for_database_blocker(factory, waiting_pid, blocking_pid):
    """从独立连接确认 PostgreSQL 的真实阻塞边，而非凭协程时序推断。"""
    from sqlalchemy import text

    try:
        async with asyncio.timeout(3):
            async with factory() as db:
                while not await db.scalar(
                    text("SELECT :blocking_pid = ANY(pg_blocking_pids(:waiting_pid))"),
                    {"waiting_pid": waiting_pid, "blocking_pid": blocking_pid},
                ):
                    await asyncio.sleep(0.01)
    except TimeoutError as error:
        raise AssertionError(f"PostgreSQL 连接 {waiting_pid} 未被持锁连接 {blocking_pid} 阻塞") from error


async def _read_run(factory, run_id):
    """清理入口使用独立回读的已提交 Run。"""
    async with factory() as db:
        return await db.get(AgentRun, run_id)


async def _cancel_pending_tasks(*tasks):
    """失败时释放本例后台协程，避免遗留事务阻塞后续清理。"""
    for task in tasks:
        if task is not None and not task.done():
            task.cancel()
    await asyncio.gather(*(task for task in tasks if task is not None), return_exceptions=True)
