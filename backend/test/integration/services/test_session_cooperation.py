"""真实 PostgreSQL 验证统一 Session 的队列、树范围和并发领取。"""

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
from yuxi.modules.agents.models.cooperation import CooperationRuntime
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
from yuxi.modules.agents.runtime.agent_backends.chatbot.state import ChatBotState
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.cooperation import SessionCooperationService, recover_cooperation_wait
from yuxi.modules.agents.services.inputs import accept_message
from yuxi.modules.agents.services.run_lifecycle import finish_run_lifecycle, settle_run
from yuxi.modules.agents.services.scheduler import dispatch_next_input
from yuxi.modules.agents.services.thread_history import ThreadHistoryService
from yuxi.modules.agents.services.threads import cancel_input, promote_input
from yuxi.modules.agents.state_projection import build_pending_interrupt_payload
from yuxi.modules.extensions.plugins.cooperation.tools import wait
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.modules.workspace.repositories.usage import save_usage
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import StateConflictError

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


async def child(tree, title="reviewer", call_id="create-reviewer"):
    """通过真实输入主链路创建成员。"""
    factory, run_id, _, uid = tree
    async with factory() as db:
        created = await SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker").create_session(
            title=title, description=f"EXPLICIT_{title}", call_id=call_id
        )
        assert set(created) == {"thread_id", "input_id", "title"}
        item = await db.get(AgentInput, created["input_id"])
        return {**created, "turn_id": item.turn_id, "run_id": item.consumed_run_id}


async def test_creation_is_idempotent_and_context_is_independent(tree):
    factory, _, root_id, _ = tree
    created = await child(tree)
    replay = await child(tree)
    assert created == replay
    async with factory() as db:
        member = await db.scalar(select(Session).where(Session.thread_id == created["thread_id"]))
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        assert member.tree_root_thread_id == root_id and member.parent_thread_id == root_id
        assert member.project_id == root.project_id and member.agent_id == root.agent_id
        run = await db.get(AgentRun, created["run_id"])
        assert "runtime" not in run.input_payload
        assert run.run_type == "chat" and run.runtime_scope_id == root_id
        assert run.input_payload["context_snapshot"]["model"] == "test:mock"
        messages = list((await db.scalars(select(Message).where(Message.session_record_id == member.id))).all())
        assert [message.content for message in messages] == ["EXPLICIT_reviewer"]
        assert "PRIVATE_ROOT_HISTORY" not in str(run.input_payload)
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == member.thread_id)) == 1
    with pytest.raises(StateConflictError, match="Idempotency-Key"):
        await child(tree, title="other", call_id="create-reviewer")


async def test_duplicate_titles_and_rename_preserve_identity(tree):
    """重名不会改变目标，用户改名后重放原请求仍指向首次创建的会话。"""
    factory, run_id, root_id, uid = tree
    title = "调研 A/B"
    first = await child(tree, title=title)
    second = await child(tree, title=title, call_id="another")
    assert first["thread_id"] != second["thread_id"]
    async with factory.begin() as db:
        member = await db.scalar(select(Session).where(Session.thread_id == first["thread_id"]))
        member.title = "新的标题"
    replay = await child(tree, title=title)
    assert replay == {**first, "title": "新的标题"}
    async with factory() as db:
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        rows = (await service.list_sessions())["sessions"]
        members = {row["thread_id"]: row for row in rows if row["parent_thread_id"] == root_id}
        assert {key: row["title"] for key, row in members.items()} == {first["thread_id"]: "新的标题", second["thread_id"]: title}
        assert all(row["root_thread_id"] == root_id for row in members.values())
        with pytest.raises(ValueError, match="目标 Session 不存在"):
            await service.send_message(thread_id="/root", content="旧路径", call_id="invalid")
        receipt = await service.send_message(thread_id=first["thread_id"], content="继续", call_id="steer")
        assert (await db.get(AgentInput, receipt["input_id"])).thread_id == first["thread_id"]


async def test_child_depth_rejects_disconnected_cycle(tree):
    """父链成环时拒绝继续派生，不能把环内节点数当成深度。"""
    factory, *_ = tree
    first = await child(tree)
    second = await child(tree, call_id="another")
    async with factory() as db:
        a = await db.scalar(select(Session).where(Session.thread_id == first["thread_id"]))
        b = await db.scalar(select(Session).where(Session.thread_id == second["thread_id"]))
        a.parent_thread_id, b.parent_thread_id = b.thread_id, a.thread_id
        await db.flush()
        with pytest.raises(ValueError, match="父级链路不完整"):
            await CooperationRepository(db).child_depth(a)


async def test_blank_title_rejected(tree):
    """空白标题不能创建协作会话。"""
    with pytest.raises(ValueError, match="标题"):
        await child(tree, title="  ")


async def test_lost_child_worker_reports_failed_turn(tree):
    """父会话通过 wait 取得失联成员的失败状态。"""

    from yuxi.modules.agents.services.leases import reconcile_expired_run_leases

    factory, run_id, root_id, uid = tree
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
        result = await service.wait(thread_id=None, reported_result_keys=[], timeout_seconds=300)
        assert result["reason"] == "results_ready"
        assert [(item["input_id"], item["status"]) for item in result["results"]] == [(member["input_id"], "failed")]
        assert result["results"][0]["error"]["type"] == "worker_lease_expired"
        assert (await db.get(AgentTurn, member["turn_id"])).status == "failed"


async def interrupt_waits(db, tree, targets):
    """为每个目标登记独立等待工具，保存父轮次的真实等待点。"""
    _, run_id, _, uid = tree
    run = await db.get(AgentRun, run_id)
    service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
    waits = []
    for index, target in enumerate(targets):
        wait = await service.wait(
            thread_id=target["thread_id"] if target else None,
            reported_result_keys=[],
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
    settled = await complete_member(factory, first, "首个结果")
    await finish_run_lifecycle(settled)

    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        resumed_run_id = turn.current_run_id
        _, acquired = await AgentRunRepository(db).mark_running(resumed_run_id, worker_id="resume-worker", lease_seconds=120)
        assert acquired
        service = SessionCooperationService(db, run_id=resumed_run_id, uid=uid, worker_id="resume-worker")
        second = await service.create_session(title="other-root", description="跨树任务", call_id="other-root", mode="root")
        queued = await service.send_message(thread_id=second["thread_id"], content="等待队头执行", mode="follow_up", call_id="queued")
        self_input = await service.send_message(thread_id=root_id, content="当前轮结束后执行", mode="follow_up", call_id="self-input")
        for receipt in (self_input, queued):
            assert (await db.get(AgentInput, receipt["input_id"])).turn_id is None

        first_report = await service.wait(thread_id=None, reported_result_keys=[], timeout_seconds=300)
        assert first_report["reason"] == "results_ready"
        assert [(item["input_id"], item["terminal"]) for item in first_report["results"]] == [
            (first["input_id"], True),
            (second["input_id"], False),
            (queued["input_id"], False),
        ]
        assert set(first_report["results"][0]) == {"thread_id", "input_id", "turn_id", "status", "terminal", "output", "error"}
        assert first_report["results"][0]["output"] == "首个结果"
        completed = await ThreadHistoryService(db).read_messages(uid=uid, thread_id=first["thread_id"], turn_id=first["turn_id"])
        assert completed["task_status"] == "completed" and completed["turn_id"] == first["turn_id"]
        [final_message] = completed["messages"]
        assert (final_message["role"], final_message["content"]) == ("assistant", "首个结果")
        pending = await ThreadHistoryService(db).read_messages(uid=uid, thread_id=second["thread_id"], input_id=queued["input_id"])
        assert pending["task_status"] == "pending" and pending["turn_id"] is None and pending["messages"] == []
        reported = [f"turn:{first['turn_id']}"]
        next_wait = await service.wait(thread_id=None, reported_result_keys=reported, timeout_seconds=300)
        assert next_wait["kind"] == "cooperation"
        await cancel_input(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=second["thread_id"],
            input_id=queued["input_id"],
            idempotency_key="cancel-queued",
        )
        cancelled = await service.wait(thread_id=None, reported_result_keys=reported, timeout_seconds=300)
        assert cancelled["reason"] == "results_ready"
        assert [(item["input_id"], item["turn_id"], item["status"]) for item in cancelled["results"] if item["terminal"]] == [
            (queued["input_id"], None, "cancelled")
        ]
        read_cancelled = await ThreadHistoryService(db).read_messages(uid=uid, thread_id=second["thread_id"], input_id=queued["input_id"])
        assert read_cancelled["task_status"] == "cancelled" and read_cancelled["messages"] == []
        reported.append(f"input:{queued['input_id']}")
        remaining = await service.wait(thread_id=None, reported_result_keys=reported, timeout_seconds=300)
        assert remaining["kind"] == "cooperation"


async def test_read_failed_task_keeps_status_and_bounded_error_without_substituting_dialogue(tree):
    """指定失败任务时保留错误摘要，详情模式也不会把输入当成最终答复。"""
    factory, _, _, uid = tree
    target = await child(tree)
    async with factory.begin() as db:
        run, acquired = await AgentRunRepository(db).mark_running(target["run_id"], worker_id="result-worker", lease_seconds=120)
        assert acquired
        await settle_run(
            db=db,
            run=run,
            worker_id="result-worker",
            status="failed",
            token_usage=None,
            error_type="execution_error",
            error_message="执行失败 " + "超" * 30_000,
        )
    async with factory() as db:
        read = await ThreadHistoryService(db).read_messages(
            uid=uid, thread_id=target["thread_id"], input_id=target["input_id"], include_tools=True
        )
    assert read["task_status"] == "failed" and "status" not in read
    assert read["messages"] == [] and read["truncated"] is True
    assert read["error"]["type"] == "execution_error"
    assert read["error"]["message"].startswith("执行失败 ")
    assert len(read["error"]["message"].encode("utf-8")) <= 512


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
        first = AIMessage(
            content="",
            tool_calls=[
                {"name": "wait", "id": "invalid", "args": {"target": "/root/reviewer"}},
                {"name": "wait", "id": "bad-timeout", "args": {"timeout_seconds": 0}},
                {"name": "wait", "id": "first", "args": {}},
                {"name": "wait", "id": "duplicate", "args": {}},
            ],
        )
        await builder.compile(checkpointer=saver).ainvoke({"messages": [first]}, config=config, context=context)

        graph = builder.compile(checkpointer=get_langgraph_checkpointer(pg_manager))
        snapshot = (await graph.aget_state(config)).values
        assert snapshot["reported_cooperation_results"] == {"turn_id": turn_id, "result_keys": [f"turn:{member['turn_id']}"]}
        replies = {msg.tool_call_id: msg for msg in snapshot["messages"] if isinstance(msg, ToolMessage)}
        assert replies["invalid"].status == "error" and "target" in replies["invalid"].content
        assert replies["bad-timeout"].status == "error" and "timeout_seconds" in replies["bad-timeout"].content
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
        idle = await service.wait(thread_id=target_id, reported_result_keys=[], timeout_seconds=300)
        assert idle["reason"] == "nothing_to_wait_for" and idle["thread_id"] == target_id
        own_wait = await service.wait(thread_id=None, reported_result_keys=[], timeout_seconds=300)
        assert own_wait["reason"] == "nothing_to_wait_for"
        with pytest.raises(ValueError, match="自身"):
            await service.wait(thread_id=root_id, reported_result_keys=[], timeout_seconds=300)
        target = await service.send_message(thread_id=target_id, content="独立工作", call_id="independent-input")
        assert set(target) == {"thread_id", "input_id"}
        input_row = await db.get(AgentInput, target["input_id"])
        assert input_row.turn_id is not None
        assert input_row.kind == "steer" and input_row.origin_metadata["created_by_run_id"] == run_id
        with pytest.raises(ValueError, match="不能为空"):
            await ThreadHistoryService(db).read_messages(uid=uid, thread_id=target_id, turn_id="")
        current = await ThreadHistoryService(db).read_messages(uid=uid, thread_id=target_id, turn_id=input_row.turn_id, include_tools=True)
        assert current["input_id"] == input_row.id and current["messages"] == []
        assert await service.send_message(thread_id=target_id, content="独立工作", call_id="independent-input") == target
        with pytest.raises(StateConflictError, match="Idempotency-Key"):
            await service.send_message(thread_id=target_id, content="独立工作", mode="follow_up", call_id="independent-input")
        unrelated = await service.wait(thread_id=None, reported_result_keys=[], timeout_seconds=300)
        assert unrelated["reason"] == "nothing_to_wait_for"
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [target])
        current = await db.get(AgentTurn, turn_id)
        assert current.waitpoint["waits"][0]["target_turn_id"] == input_row.turn_id

    async with factory() as db:
        queued = await accept_message(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=target_id,
            idempotency_key="next-independent-input",
            mode="follow_up",
            messages=[build_chat_input_message("下一轮工作")],
        )
    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"

    settled = await complete_member(factory, {"run_id": input_row.consumed_run_id}, "只返回原轮的结果")
    await finish_run_lifecycle(settled)
    async with factory() as db:
        new_turn = (await db.get(AgentInput, queued["input_id"])).turn_id
        assert new_turn and new_turn != input_row.turn_id
        resumed = await db.get(AgentRun, (await db.get(AgentTurn, turn_id)).current_run_id)
        result = (await db.get(Message, resumed.input_message_id)).extra_metadata["resume"]["wait-0"]
        assert result["reason"] == "results_ready"
        [item] = result["results"]
        assert (item["thread_id"], item["turn_id"], item["output"]) == (target_id, input_row.turn_id, "只返回原轮的结果")


async def test_target_wait_marks_inputs_steered_into_reported_turn(tree):
    """定向等待报告的是目标 Turn，默认等待不会再报告并入该轮的派发。"""
    factory, run_id, root_id, uid = tree
    target = await child(tree)
    async with factory() as db:
        turn_id = (await db.get(AgentRun, run_id)).turn_id
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        dispatched = await service.send_message(thread_id=target["thread_id"], content="并入该轮", mode="follow_up", call_id="steer-task")
        assert (await db.get(AgentInput, dispatched["input_id"])).turn_id is None
        await promote_input(
            db=db,
            scope=ActorScope(uid=uid, app_id=None),
            thread_id=target["thread_id"],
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
        call = AIMessage(content="", tool_calls=[{"name": "wait", "id": "target", "args": {"thread_id": target["thread_id"]}}])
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
                    await service.wait(thread_id=target, reported_result_keys=[], timeout_seconds=300)
                with pytest.raises(ValueError, match="线程不存在或不可见"):
                    await ThreadHistoryService(db).read_messages(uid=uid, thread_id=target)
            foreign_run = await db.get(AgentRun, foreign_run_id)
            with pytest.raises(ValueError, match="任务不存在或不属于"):
                await ThreadHistoryService(db).read_messages(uid=uid, thread_id=foreign_thread, turn_id=foreign_run.turn_id)
    finally:
        await cleanup_agent_run_threads(factory, [foreign_thread])


async def test_steer_resumes_original_waits_and_follow_up_stays_queued(tree):
    """引导恢复原等待工具，后续任务继续排队。"""
    factory, run_id, root_id, uid = tree
    first = await child(tree)
    second = await child(tree, title="second", call_id="create-second")
    children = [first, second]
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, children)

    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"
        _, acquired = await AgentRunRepository(db).mark_running(first["run_id"], worker_id="child-worker", lease_seconds=120)
        assert acquired
        service = SessionCooperationService(db, run_id=first["run_id"], uid=uid, worker_id="child-worker")
        queued = await service.send_message(thread_id=root_id, content="下轮再核对", mode="follow_up", call_id="next-work")
        assert (await db.get(AgentInput, queued["input_id"])).status == "pending"
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"
        message = await service.send_message(thread_id=root_id, content="需要确认范围", call_id="ask-root")

    async with factory() as db:
        resumed_run_id = (await db.get(AgentTurn, turn_id)).current_run_id
        assert resumed_run_id != run_id
    # 重扫不得新增恢复 Run，正文由已消费的 Input 提供。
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
        assert (await db.get(AgentInput, queued["input_id"])).status == "pending"
        [body] = await AgentInputRepository(db).list_messages(message["input_id"])
        assert (body.content, body.run_id, body.extra_metadata["cooperation_sender_thread_id"]) == (
            "需要确认范围",
            resumed_run_id,
            first["thread_id"],
        )


async def test_idle_cooperation_steer_cannot_carry_user_work_past_quota(tree, monkeypatch):
    """软配额只允许协作队头启动，后面的用户引导仍要排队。"""
    factory, run_id, _, uid = tree
    target = await child(tree)
    await complete_member(factory, target, "首轮结束")
    target_id = target["thread_id"]
    monkeypatch.setenv("WORKSPACE_QUOTA_BYTES", "65536")
    async with factory.begin() as db:
        agent_slug = await db.scalar(select(Session.agent_id).where(Session.thread_id == target_id))
        await save_usage(db, uid, 65536, utc_now())

    # 先记录两项接收，模拟提交后调度暂不可用。
    with monkeypatch.context() as deferred:
        deferred.setattr("yuxi.modules.agents.services.cooperation.dispatch_next_input", AsyncMock())
        deferred.setattr("yuxi.modules.agents.services.inputs.dispatch_next_input", AsyncMock())
        async with factory() as db:
            service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
            directed = await service.send_message(thread_id=target_id, content="继续协作", call_id="quota-steer")
            user = await accept_message(
                db=db,
                scope=ActorScope(uid=uid, app_id=None),
                thread_id=target_id,
                idempotency_key="user-over-quota",
                mode="steer",
                messages=[build_chat_input_message("用户追加工作")],
            )

    await dispatch_next_input(uid=uid, agent_slug=agent_slug, thread_id=target_id)
    async with factory() as db:
        assert (await db.get(AgentInput, directed["input_id"])).status == "consumed"
        pending = await db.get(AgentInput, user["input_id"])
        assert pending.status == "pending" and pending.turn_id is None


async def test_stop_during_cross_tree_delivery_rejects_late_message(tree, monkeypatch):
    """来源树在目标解析后停止，即使来源 Run 仍持有租约，也不能再向另一棵树写入。"""
    factory, run_id, root_id, uid = tree
    async with factory() as db:
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        target = await service.create_session(title="独立会话", description="独立工作", call_id="other", mode="root")
        resolve = service.require_target

        async def stop_after_resolution(caller, thread_id):
            """模拟等待目标会话锁期间，另一事务已提交停止意图，尚未逐个取消。"""
            member = await resolve(caller, thread_id)
            async with factory.begin() as control:
                control.add(CooperationRuntime(tree_root_thread_id=root_id, stopped=True))
            return member

        monkeypatch.setattr(service, "require_target", stop_after_resolution)
        with pytest.raises(StateConflictError, match="协作树已停止"):
            await service.send_message(thread_id=target["thread_id"], content="迟到的消息", call_id="late")

    async with factory() as db:
        inputs = await db.scalars(select(AgentInput.id).where(AgentInput.thread_id == target["thread_id"]))
        assert inputs.all() == [target["input_id"]]


async def test_cancelled_queued_dispatch_resumes_wait_without_scan(tree):
    """排队工作没有目标 Turn，取消后也要唤醒派发方的等待。"""
    factory, run_id, _, uid = tree
    target = await child(tree)
    async with factory() as db:
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        queued = await service.send_message(thread_id=target["thread_id"], content="排队", mode="follow_up", call_id="queued")
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [None])
    async with factory() as db:
        await cancel_input(db=db, scope=ActorScope(uid=uid, app_id=None), **queued, idempotency_key="cancel-queued")

    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        assert turn.current_run_id != run_id
        resume = await db.get(AgentRun, turn.current_run_id)
        result = (await db.get(Message, resume.input_message_id)).extra_metadata["resume"]["wait-0"]
        assert result["reason"] == "results_ready"
        assert [(item["input_id"], item["turn_id"], item["status"]) for item in result["results"] if item["terminal"]] == [
            (queued["input_id"], None, "cancelled")
        ]


async def test_committed_tree_stop_blocks_wakeup_before_member_cancellation(tree, monkeypatch):
    """停止意图已经提交但成员还没取消时，就绪引导也不能领取等待点。"""
    factory, run_id, root_id, uid = tree
    member = await child(tree)
    async with factory.begin() as db:
        turn_id = await interrupt_waits(db, tree, [member])
        _, acquired = await AgentRunRepository(db).mark_running(member["run_id"], worker_id="child-worker", lease_seconds=120)
        assert acquired
    monkeypatch.setattr("yuxi.modules.agents.services.cooperation.dispatch_next_input", AsyncMock())
    async with factory() as db:
        service = SessionCooperationService(db, run_id=member["run_id"], uid=uid, worker_id="child-worker")
        message = await service.send_message(thread_id=root_id, content="请继续", call_id="pending-steer")
        assert (await db.get(AgentInput, message["input_id"])).status == "pending"
        await db.merge(CooperationRuntime(tree_root_thread_id=root_id, stopped=True))
        await db.commit()

    await recover_cooperation_wait(turn_id)
    async with factory() as db:
        turn = await db.get(AgentTurn, turn_id)
        assert turn.status == "waiting" and turn.current_run_id == run_id
        assert (await db.get(AgentInput, message["input_id"])).status == "pending"
        assert await db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.turn_id == turn_id)) == 1


@pytest.mark.parametrize("route", [None, ("assistant_channel", "feishu"), ("assistant_wakeup", "internal")])
async def test_promoted_follow_up_only_wakes_an_ordinary_cooperation_wait(tree, route):
    """普通轮次只消费选中的引导，专属轮次等协作结果且保留网页输入。"""
    factory, run_id, root_id, uid = tree
    target = await child(tree)
    async with factory.begin() as db:
        if route:
            current = await db.get(AgentRun, run_id)
            current.source, current.channel = route
            current.external_id = "original"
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
                channel="web",
                messages=[build_chat_input_message(text)],
            )
            queued.append(receipt["input_id"])
        assert (await db.get(AgentTurn, turn_id)).status == "waiting"
        options = {"scope": scope, "thread_id": root_id, "input_id": queued[1], "idempotency_key": "promote-wait-input"}
        promoted = await promote_input(db=db, **options)
        assert await promote_input(db=db, **options) == promoted

    if route:
        async with factory() as db:
            assert (await db.get(AgentTurn, turn_id)).waiting_for_cooperation
        await complete_member(factory, target, "协作结果")
        await recover_cooperation_wait(turn_id)
    async with factory() as db:
        assert (await db.get(AgentInput, queued[0])).status == "pending"
        wake_input = await db.get(AgentInput, queued[1])
        assert wake_input.kind == "steer"
        turn = await db.get(AgentTurn, turn_id)
        resumed = await db.get(AgentRun, turn.current_run_id)
        assert resumed.status == "pending" and resumed.resume_from_run_id == run_id
        payload = (await db.get(Message, resumed.input_message_id)).extra_metadata["resume"]["wait-0"]
        if route:
            assert (resumed.source, resumed.external_id, payload["reason"]) == (route[0], "original", "results_ready")
            assert wake_input.status == "pending" and wake_input.consumed_run_id is None
            return
        assert (wake_input.status, wake_input.turn_id, wake_input.consumed_run_id) == ("consumed", turn_id, resumed.id)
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
                    {"child": member["thread_id"], "run": run_id},
                )
        with pytest.raises(IntegrityError, match="fk_sessions_tree_owner|fk_sessions_project_uid"):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE sessions SET uid='other-owner' WHERE thread_id=:thread"),
                    {"thread": member["thread_id"]},
                )
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        assert root.thread_id == root.tree_root_thread_id


async def test_caller_rechecks_cached_run_after_lease_expiry(tree):
    """另一事务收回租约后，协作调用不能使用已加载的 Run。"""
    factory, run_id, _, uid = tree
    async with factory() as reader:
        cached_run = await reader.get(AgentRun, run_id)
        async with factory.begin() as writer:
            current_run = await writer.get(AgentRun, run_id)
            current_run.lease_expires_at = utc_now() - timedelta(seconds=1)

        assert cached_run.lease_expires_at > utc_now()
        service = SessionCooperationService(reader, run_id=run_id, uid=uid, worker_id="root-worker")
        with pytest.raises(ValueError, match="有效租约"):
            await service.caller()


async def complete_member(factory, member, content):
    """持久化精确输出，供跨轮任务观察断言使用。"""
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
        await settle_run(db=db, run=run, worker_id="result-worker", status="completed", token_usage=None)
        await db.commit()
        return run


async def test_tool_cancel_replays_same_turn_and_rejects_different_target(tree):
    """协作取消复用已锁定的目标，重放不能改变目标或重复提交取消。"""
    factory, run_id, _, uid = tree
    first = await child(tree)
    second = await child(tree, title="other", call_id="create-other")
    async with factory() as db:
        service = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker")
        request = dict(thread_id=first["thread_id"], turn_id=first["turn_id"], call_id="stop")
        receipt = await service.cancel_turn(**request)
        assert receipt == {"thread_id": first["thread_id"], "turn_id": first["turn_id"], "status": "accepted"}
        assert await service.cancel_turn(**request) == receipt
        with pytest.raises(ValueError, match="目标 Session 已变化"):
            await service.cancel_turn(thread_id=second["thread_id"], turn_id=second["turn_id"], call_id="stop")
    async with factory() as db:
        assert (await db.get(AgentTurn, first["turn_id"])).status == "cancelled"
        assert (await db.get(AgentTurn, second["turn_id"])).status == "running"


async def test_expired_lease_failure_does_not_block_other_runs(tree, monkeypatch):
    """单条失联收敛失败后，另一条 Run 的失败终态仍持久化。"""

    from yuxi.modules.agents.services.leases import reconcile_expired_run_leases

    factory, _, _, _ = tree
    bad = await child(tree, title="bad-lease", call_id="bad-lease")
    good = await child(tree, title="good-lease", call_id="good-lease")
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
