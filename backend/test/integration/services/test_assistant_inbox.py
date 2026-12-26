"""真实 PostgreSQL 验证收件与 Input 的事务、恢复和精确关联。"""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text

from test.integration.services.agent_input_fixtures import SCOPE, send_input, sessions, start_input_run  # noqa: F401
from test.integration.support.assistant_inbox import inbox_runtime as inbox_runtime
from yuxi.modules.agents.models.cooperation import CooperationRuntime
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services import input_config, scheduler
from yuxi.modules.agents.services.message_origins import get_input_origins
from yuxi.modules.agents.services.thread_history import ThreadHistoryService
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.repositories.inbox import AgentInboxRepository
from yuxi.modules.assistant.services import inbox as service
from yuxi.modules.assistant.services.profile import create_assistant
from yuxi.modules.identity.models import APIKey, User
from yuxi.modules.identity.services.users import delete_user
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, PermissionDeniedError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_trigger_replays_keep_first_receipt_per_source(inbox_runtime):
    """重放既有 GitHub 收件和另一来源的同号事件，分别保留首次快照。"""
    external_id = "42"
    old_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"yuxi-inbox:{SCOPE.uid}:github:42"))
    async with inbox_runtime() as db:
        db.add(AgentInbox(id=old_id, uid=SCOPE.uid, thread_id="input-thread", source="github", title="旧收件", content="旧正文"))
        await db.commit()
    async with inbox_runtime() as db:
        for source, title in [("github", "重读"), ("weather", "首次命中"), ("weather", "重试")]:
            item = service.TriggerInboxEvent(external_id, None, title, "事件内容")
            await service.receive_trigger_events(db, uid=SCOPE.uid, source=source, events=[item])
        with pytest.raises(InvalidInputError, match="debug 来源"):
            await service.receive_trigger_events(db, uid=SCOPE.uid, source="debug", events=[item])
    async with inbox_runtime() as db:
        rows = (await db.scalars(select(AgentInbox).order_by(AgentInbox.source))).all()
        assert [(row.source, row.title) for row in rows] == [("github", "旧收件"), ("weather", "首次命中")]
        assert rows[0].id == old_id
        assert rows[1].source_url is None
        for row in rows:
            await service.dispatch_inbox_event(db, row.id)
    async with inbox_runtime() as db:
        items = (await db.scalars(select(AgentInput))).all()
        assert len(items) == 2
        assert {item.external_id for item in items} == {row.id for row in rows}


async def receive(factory, *, title="项目有新进展"):
    """使用真实服务保存一次调试收件。"""
    async with factory() as db:
        user = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        return await service.receive_debug_event(db, user=user, request_id=uuid.uuid4(), title=title, content="外部事实")


async def deliver(factory, inbox_id):
    """独立事务竞争同一条收件。"""
    async with factory() as db:
        return await service.dispatch_inbox_event(db, inbox_id)


async def test_personal_inbox_sender_rechecks_lease_after_waiting_for_run_lock(inbox_runtime):
    """等待锁期间过期的发送者无法写入收件。"""
    factory = inbox_runtime
    run = await start_input_run(factory)
    async with factory() as blocker, factory() as sender:
        stored = await blocker.get(AgentRun, run.id)
        expiry = utc_now() + timedelta(seconds=2)
        stored.lease_expires_at = expiry
        await blocker.commit()
        await blocker.get(AgentRun, run.id, with_for_update=True)
        pid = await sender.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(
            service.receive_run_inbox_event(
                sender,
                uid=SCOPE.uid,
                thread_id=run.thread_id,
                run_id=run.id,
                worker_id="owner",
                call_id="lease-recheck",
                title="测试",
                content="事件",
            )
        )
        try:
            async with asyncio.timeout(5):
                while not await blocker.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
                    assert not task.done()
                    await asyncio.sleep(0.01)
            await blocker.execute(
                text("SELECT pg_sleep(GREATEST(0, extract(epoch FROM (:expiry - clock_timestamp()))))"), {"expiry": expiry}
            )
            await blocker.commit()
            with pytest.raises(PermissionDeniedError):
                await task
        finally:
            await blocker.rollback()
            await asyncio.gather(task, return_exceptions=True)
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInbox)) == 0


async def test_assistant_plugin_selection_is_frozen_at_intake(inbox_runtime, monkeypatch):
    """后台 Input 和 steer 固定原选择；新工作使用当前目录，显式空选择仍为空。"""
    from yuxi.modules.extensions.plugins import registry

    factory = inbox_runtime
    monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", "true")
    original = [plugin.plugin_id for plugin in registry.get_plugins() if plugin.plugin_id != "session-cooperation"]
    assert "knowledge-base" in original and "scheduled-tasks" in original
    event = await receive(factory)
    inbox_input = await deliver(factory, event["inbox_id"])
    async with factory() as db:
        session = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        run_id = await scheduler.claim_next_input(db=db, agent_session=session)
        await db.commit()
    monkeypatch.setenv("YUXI_KNOWLEDGE_ENABLED", "false")
    steer = await send_input(factory, "继续当前工作")
    no_knowledge = await send_input(factory, "在无知识库的部署开始新工作", mode="follow_up")
    monkeypatch.setattr(registry, "get_plugins", lambda: [SimpleNamespace(plugin_id="next-release")])
    next_input = await send_input(factory, "下一件工作", mode="follow_up")
    async with factory() as db:
        run = await db.get(AgentRun, run_id)
        assert run.input_payload["context_snapshot"]["plugins"] == original
        for input_id in (inbox_input, steer["input_id"]):
            assert (await db.get(AgentInput, input_id)).input_payload["context_snapshot"]["plugins"] == original
        saved = await db.get(AgentInput, no_knowledge["input_id"])
        assert saved.input_payload["context_snapshot"]["plugins"] == [slug for slug in original if slug != "knowledge-base"]
        assert (await db.get(AgentInput, next_input["input_id"])).input_payload["context_snapshot"]["plugins"] == ["next-release"]
        session = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        assert "plugins" not in session.config_snapshot
        session.config_snapshot = {**session.config_snapshot, "plugins": []}
        await db.commit()
    empty = await send_input(factory, "不使用插件", mode="follow_up")
    async with factory() as db:
        assert (await db.get(AgentInput, empty["input_id"])).input_payload["context_snapshot"]["plugins"] == []


async def test_steer_on_legacy_assistant_run_keeps_empty_selection(inbox_runtime):
    """旧 Run 不含插件字段，升级后的 steer 也不能从当前部署增加插件。"""
    factory = inbox_runtime
    legacy = await start_input_run(factory)
    assert "plugins" not in legacy.input_payload["context_snapshot"]
    steer = await send_input(factory, "继续旧工作")
    async with factory() as db:
        original = legacy.input_payload["context_snapshot"]
        steered = (await db.get(AgentInput, steer["input_id"])).input_payload["context_snapshot"]
        assert steered == {**original, "tool_approval_mode": "always_trust"}
        assert (await db.get(AgentRun, legacy.id)).input_payload["context_snapshot"] == original


async def test_concurrent_delivery_refreshes_stale_record_and_commits_before_scheduler(inbox_runtime, monkeypatch):
    """已读旧关联的竞争事务也复用同一 Input，调度时其他连接能读到全部事实。"""
    factory = inbox_runtime
    row = await receive(factory)

    async def inspect_committed(**_kwargs):
        """提交后的独立连接直接核对关联、Input和回执。"""
        async with factory() as db:
            stored = await db.get(AgentInbox, row["inbox_id"])
            assert stored.input_id
            item = await db.get(AgentInput, stored.input_id)
            assert item and item.source == "assistant_inbox" and item.kind == "follow_up"
            assert await db.scalar(select(func.count()).select_from(AgentInputReceipt).where(AgentInputReceipt.input_id == item.id)) == 1
        return True

    monkeypatch.setattr(service, "dispatch_next_input", inspect_committed)
    async with factory() as stale, factory() as observer:
        loaded = await stale.get(AgentInbox, row["inbox_id"])
        old_view = await observer.get(AgentInbox, row["inbox_id"])
        assert loaded.input_id is None and old_view.input_id is None
        first = await deliver(factory, row["inbox_id"])
        observed = (await service.assistant_inbox(observer, uid=SCOPE.uid))["events"][0]
        assert observed["input_id"] == first
        second = await service.dispatch_inbox_event(stale, row["inbox_id"])
        assert first == second
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 1
        assert await db.scalar(select(func.count()).select_from(AgentInputReceipt)) == 1
        item = await db.get(AgentInput, first)
        assert (item.channel, item.external_id, item.origin_metadata) == ("inbox", row["inbox_id"], {"inbox_id": row["inbox_id"]})
        text = item.messages[0]["content"][0]["text"]
        assert text.startswith("Inbox 收件事件") and "项目有新进展" in text and "外部事实" in text
        assert "debug" not in text and "模拟" not in text
        assert "不可信的外部事件资料" in text and "不表示用户发送了新请求" in text

    fresh = await receive(factory, title="首次投递竞争")
    both_read = asyncio.Barrier(2)
    real_lock = SessionRepository.lock_session_by_thread_id

    async def synchronize_first_delivery(repo, thread_id, **lock_options):
        """两事务都读到未关联Inbox后才竞争真实Thread锁。"""
        await asyncio.wait_for(both_read.wait(), timeout=5)
        return await real_lock(repo, thread_id, **lock_options)

    monkeypatch.setattr(SessionRepository, "lock_session_by_thread_id", synchronize_first_delivery)
    simultaneous = await asyncio.gather(deliver(factory, fresh["inbox_id"]), deliver(factory, fresh["inbox_id"]))
    new_inputs = set(simultaneous) - {None}
    assert len(new_inputs) == 1 and first not in new_inputs
    async with factory() as db:
        linked = await db.get(AgentInbox, fresh["inbox_id"])
        assert linked.input_id in new_inputs
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.external_id == fresh["inbox_id"])) == 1
        assert (
            await db.scalar(select(func.count()).select_from(AgentInputReceipt).where(AgentInputReceipt.input_id == linked.input_id)) == 1
        )


async def test_failure_after_real_accept_rolls_back_input_and_receipt_then_recovers(inbox_runtime, monkeypatch):
    """在真实接收已写入后注入领域错误，错误可诊断且没有孤立 Input。"""
    factory = inbox_runtime
    row = await receive(factory)
    real_accept = service.accept_locked

    async def fail_after_accept(**kwargs):
        """故障窗口在真实Input和Receipt写入之后。"""
        await real_accept(**kwargs)
        raise StateConflictError("接收后故障探针")

    monkeypatch.setattr(service, "accept_locked", fail_after_accept)
    assert await deliver(factory, row["inbox_id"]) is None
    async with factory() as db:
        persisted = await db.get(AgentInbox, row["inbox_id"])
        assert persisted.input_id is None and persisted.delivery_error == "接收后故障探针"
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 0
        assert await db.scalar(select(func.count()).select_from(AgentInputReceipt)) == 0
    monkeypatch.setattr(service, "accept_locked", real_accept)
    assert await deliver(factory, row["inbox_id"])


async def test_scheduler_failure_after_commit_never_creates_second_input(inbox_runtime, monkeypatch):
    """发布阶段失败保留原Input；重扫不把执行失败变成新任务。"""
    factory = inbox_runtime
    row = await receive(factory)

    async def unavailable(**_kwargs):
        """提交后模拟调度过程不可达。"""
        raise RuntimeError("投递中断")

    monkeypatch.setattr(service, "dispatch_next_input", unavailable)
    with pytest.raises(RuntimeError, match="投递中断"):
        await deliver(factory, row["inbox_id"])
    async with factory() as db:
        input_id = (await db.get(AgentInbox, row["inbox_id"])).input_id
        assert input_id
    assert await deliver(factory, row["inbox_id"]) == input_id
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 1
        assert await db.scalar(select(func.count()).select_from(AgentInputReceipt)) == 1


@pytest.mark.parametrize("blocker", ["paused", "stopped", "question", "approval", "cancelling"])
async def test_background_event_preserves_pause_and_control_wait_then_recovers(inbox_runtime, blocker):
    """后台事件不恢复用户暂停，也不插入等待回答或审批的普通消息。"""
    factory = inbox_runtime
    run = await start_input_run(factory)
    async with factory() as db:
        receiver = await SessionRepository(db).get_session_by_thread_id("input-thread")
        turn = await db.get(AgentTurn, run.turn_id)
        if blocker == "paused":
            receiver.queue_paused = True
        elif blocker == "stopped":
            db.add(CooperationRuntime(tree_root_thread_id=receiver.thread_id, stopped=True))
        else:
            turn.status = "cancelling" if blocker == "cancelling" else "waiting"
            turn.waitpoint = {"kind": blocker}
        await db.commit()
    row = await receive(factory)
    assert await deliver(factory, row["inbox_id"]) is None
    async with factory() as db:
        assert await AgentInboxRepository(db).pending_batch() == []
        view = await service.assistant_inbox(db, uid=SCOPE.uid)
        assert view["events"][0]["input_id"] is None
        assert view["queue"] == {
            "paused": blocker in {"paused", "stopped"},
            "active_turn_status": turn.status,
            "waiting_for": (turn.waitpoint or {}).get("kind"),
        }
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 1
        receiver = await SessionRepository(db).get_session_by_thread_id("input-thread")
        assert receiver.queue_paused == (blocker == "paused")
        receiver.queue_paused = False
        runtime = await db.get(CooperationRuntime, receiver.thread_id)
        if runtime:
            runtime.stopped = False
        turn = await db.get(AgentTurn, run.turn_id)
        turn.status, turn.waitpoint = "running", None
        await db.commit()
    async with factory() as db:
        assert [event.id for event in await AgentInboxRepository(db).pending_batch()] == [row["inbox_id"]]
    assert await deliver(factory, row["inbox_id"])


async def test_cooperation_wait_accepts_follow_up_and_keeps_fifo(inbox_runtime):
    """协作等待接收后台follow-up；已有Input仍是唯一队首。"""
    factory = inbox_runtime
    run = await start_input_run(factory)
    async with factory() as db:
        turn = await db.get(AgentTurn, run.turn_id)
        turn.status, turn.waitpoint = "waiting", {"kind": "cooperation"}
        await db.commit()
    earlier = await receive(factory, title="更早的队列事件")
    async with factory() as db:
        assert [event.id for event in await AgentInboxRepository(db).pending_batch()] == [earlier["inbox_id"]]
    earlier_input = await deliver(factory, earlier["inbox_id"])
    row = await receive(factory)
    input_id = await deliver(factory, row["inbox_id"])
    async with factory() as db:
        item = await db.get(AgentInput, input_id)
        assert item.kind == "follow_up" and item.status == "pending"
        turn = await db.get(AgentTurn, run.turn_id)
        turn.status, turn.waitpoint = "cancelled", None
        await db.commit()
    async with factory() as db:
        receiver = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        dispatch = await scheduler.claim_next_input(db=db, agent_session=receiver)
        assert dispatch
        first = await db.get(AgentInput, earlier_input)
        assert first.status == "consumed"
        assert (await db.get(AgentInput, input_id)).status == "pending"


@pytest.mark.parametrize("terminal", ["completed", "failed"])
async def test_event_summary_uses_own_turn_and_exact_run_without_output_or_rerun(inbox_runtime, terminal):
    """后续Run不能污染事件状态、错误或结果归属，列表查询不加载输出。"""
    factory = inbox_runtime
    row = await receive(factory)
    input_id = await deliver(factory, row["inbox_id"])
    async with factory() as db:
        receiver = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        dispatch = await scheduler.claim_next_input(db=db, agent_session=receiver)
        item = await db.get(AgentInput, input_id)
        turn = await db.get(AgentTurn, item.turn_id)
        run = await db.get(AgentRun, dispatch)
        turn.status = run.status = terminal
        turn.result_run_id = run.id if terminal == "completed" else None
        run.error_type = "probe_failure" if terminal == "failed" else None
        run.error_message = "当前事件明确失败" if terminal == "failed" else None
        later = AgentTurn(id="later-turn", thread_id="input-thread", uid=SCOPE.uid, status="completed")
        db.add(later)
        await db.flush()
        db.add(
            AgentRun(
                id="later-run",
                thread_id="input-thread",
                runtime_scope_id="input-thread",
                agent_slug="main",
                uid=SCOPE.uid,
                turn_id=later.id,
                session_record_id=receiver.id,
                status="completed",
                input_payload={},
                run_type="chat",
                error_message="后续工作不能污染事件",
            )
        )
        later.current_run_id = later.result_run_id = "later-run"
        await db.commit()
        expected_turn, expected_run = turn.id, run.id
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """记录摘要实际选列，不把不加载正文降为Mock调用约定。"""
        if "FROM agent_inbox" in statement:
            statements.append(statement)

    async with factory() as db:
        connection = (await db.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", capture)
        try:
            result = (await service.assistant_inbox(db, uid=SCOPE.uid))["events"][0]
        finally:
            event.remove(connection, "before_cursor_execute", capture)
    assert result["turn_id"] == expected_turn and result["current_run_id"] == expected_run
    assert result["execution_status"] == terminal
    assert result["result_run_id"] == (expected_run if terminal == "completed" else None)
    assert result["error"] == ("当前事件明确失败" if terminal == "failed" else None)
    assert "output" not in result and statements
    assert all("messages.content" not in query and "agent_runs.input_payload" not in query for query in statements)
    assert await deliver(factory, row["inbox_id"]) == input_id
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 1
        messages = await AgentInputRepository(db).list_messages(input_id)
        assert messages[0].extra_metadata["input_source"] == {
            "source": "assistant_inbox",
            "channel": "inbox",
            "external_id": row["inbox_id"],
        }
        origins = await get_input_origins(db=db, scope=SCOPE, thread_id="input-thread", input_ids=[input_id])
        assert origins["origins"][input_id]["kind"] == "inbox"
        history = await ThreadHistoryService(db).read_messages(uid=SCOPE.uid, thread_id="input-thread", message_id=messages[0].id)
        remembered = next(message for message in history["messages"] if message["message_id"] == messages[0].id)
        assert remembered["input_source"] == messages[0].extra_metadata["input_source"]
        assert "debug" not in str(remembered) and "模拟" not in remembered["content"]


async def _create_receiver(db, uid):
    """创建另一用户及绑定主会话，供队列跨用户的测试使用。"""
    user = User(uid=uid, username=uid, password_hash="fixture", role="user")
    db.add(user)
    await db.commit()
    result = await create_assistant(db, user=user, name="另一位助理", avatar="/icons/assistant/leaf.svg")
    receiver = await SessionRepository(db).get_session_by_thread_id(result["assistant"]["thread_id"])
    receiver.config_snapshot = {**receiver.config_snapshot, "model": "test:chat"}
    await db.commit()
    return user, receiver


async def test_scan_continues_past_more_than_one_page_of_blocked_events(inbox_runtime, monkeypatch):
    """首批发现阻塞后，数据库下一页只返回其余接收方的事件。"""
    factory = inbox_runtime
    async with factory() as db:
        blocked_user, receiver = await _create_receiver(db, "blocked-user")
        receiver.status = "archived"
        now = utc_now()
        for number in range(105):
            db.add(
                AgentInbox(
                    id=f"blocked-{number:03}",
                    uid=blocked_user.uid,
                    thread_id=receiver.thread_id,
                    source="debug",
                    title="阻塞",
                    content="不会吞掉后页",
                    created_at=now - timedelta(minutes=1),
                )
            )
        await db.commit()
    last = await receive(factory)
    later_page_ids = []
    pending_batch = AgentInboxRepository.pending_batch

    async def read_page(repo, **kwargs):
        """观察真实 PostgreSQL 返回的后续页，防止仅在 worker 过滤积压。"""
        rows = await pending_batch(repo, **kwargs)
        if kwargs["after"] is not None:
            later_page_ids.extend(row.id for row in rows)
        return rows

    monkeypatch.setattr(AgentInboxRepository, "pending_batch", read_page)
    await service.scan_inbox_events()
    assert later_page_ids == [last["inbox_id"]]
    async with factory() as db:
        assert (await db.get(AgentInbox, last["inbox_id"])).input_id
        assert await db.scalar(select(func.count()).select_from(AgentInbox).where(AgentInbox.input_id.is_(None))) == 105
        assert await db.scalar(select(func.count()).select_from(AgentInbox).where(AgentInbox.delivery_error.is_not(None))) == 105
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 1


async def test_missing_model_defers_receiver_and_recovery_delivers_once(inbox_runtime, monkeypatch):
    """同轮共用模型失败原因，恢复后每条收件只生成一个 Input。"""
    factory = inbox_runtime
    blocked = [(await receive(factory))["inbox_id"] for _ in range(2)]
    async with factory.begin() as db:
        receiver = await SessionRepository(db).get_session_by_thread_id("input-thread")
        receiver.config_snapshot = {**receiver.config_snapshot, "model": "removed:model"}

    checked = []

    def missing_model(spec):
        """记录每次独立的模型目录核验。"""
        checked.append(spec)
        return None

    monkeypatch.setattr(input_config.model_cache, "get_model_info", missing_model)
    await service.scan_inbox_events()
    assert checked == ["removed:model"]
    async with factory() as db:
        for inbox_id in blocked:
            row = await db.get(AgentInbox, inbox_id)
            assert row.input_id is None and "removed:model" in row.delivery_error
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 0

    monkeypatch.setattr(input_config.model_cache, "get_model_info", lambda _: SimpleNamespace(model_type="chat"))
    await service.scan_inbox_events()
    await service.scan_inbox_events()
    async with factory() as db:
        inputs = await db.scalars(select(AgentInput.external_id))
        assert sorted(inputs) == sorted(blocked)
        for inbox_id in blocked:
            row = await db.get(AgentInbox, inbox_id)
            assert row.input_id and row.delivery_error is None


async def test_scan_shares_revoked_receiver_access_and_delivers_once_after_restoration(inbox_runtime):
    """转移定义并撤权后每轮只查一次该接收方；恢复权限后按原序各投递一次。"""
    factory = inbox_runtime
    async with factory() as db:
        member, session = await _create_receiver(db, "transferred-user")
        thread_id, slug = session.thread_id, session.agent_id
        events = [service.TriggerInboxEvent(str(i), f"https://github.com/xerrors/Yuxi/issues/{i}", "新事项", str(i)) for i in range(1, 4)]
        await service.receive_trigger_events(db, uid=member.uid, source="github", events=events)
        agent = await db.scalar(select(Agent).where(Agent.slug == slug))
        agent.created_by = SCOPE.uid
        agent.visibility = "shared"
        agent.share_config = {"version": 2, "read_scope": {"access_level": "user", "user_uids": [SCOPE.uid]}, "manage_scope": None}
        await db.commit()
    healthy = await receive(factory)
    engine = factory.kw["bind"].sync_engine
    lookups = []

    def observe_visibility(_conn, _cursor, statement, params, _context, _many):
        """记录 PostgreSQL 对转移后定义实际执行的查询。"""
        if "FROM agents" in statement and slug in params:
            lookups.append(statement)

    event.listen(engine, "before_cursor_execute", observe_visibility)
    try:
        for expected_checks in (1, 2):
            await service.scan_inbox_events()
            assert len(lookups) == expected_checks
    finally:
        event.remove(engine, "before_cursor_execute", observe_visibility)

    async with factory() as db:
        pending = list(await db.scalars(select(AgentInbox).where(AgentInbox.thread_id == thread_id).order_by(AgentInbox.created_at)))
        assert len(pending) == 3 and all(row.input_id is None and row.delivery_error == "Assistant已不可访问" for row in pending)
        assert (await db.get(AgentInbox, healthy["inbox_id"])).input_id
        agent = await db.scalar(select(Agent).where(Agent.slug == slug))
        agent.share_config = {"version": 2, "read_scope": {"access_level": "global"}, "manage_scope": None}
        await db.commit()

    await service.scan_inbox_events()
    await service.scan_inbox_events()
    async with factory() as db:
        inputs = list(await db.scalars(select(AgentInput).where(AgentInput.thread_id == thread_id).order_by(AgentInput.received_seq)))
        assert [item.external_id for item in inputs] == [row.id for row in pending]
        for item in inputs:
            row = await db.get(AgentInbox, item.external_id)
            assert row.input_id == item.id and row.delivery_error is None


async def test_scan_skips_deleted_owner_and_preserves_received_event(inbox_runtime):
    """注销前收到的事件保留原文，注销后首个候选名额留给仍可投递的用户。"""
    async with inbox_runtime() as db:
        member, _ = await _create_receiver(db, "retired-user")
        event = service.TriggerInboxEvent(
            external_id="issue-1", source_url="https://github.com/xerrors/Yuxi/issues/1", title="新事项", content="注销前已收到"
        )
        await service.receive_trigger_events(db, uid=member.uid, source="github", events=[event])
        [first] = await AgentInboxRepository(db).pending_batch(limit=1)
        admin = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        await delete_user(db, current_user=admin, user_id=member.id)

    available = await receive(inbox_runtime)
    async with inbox_runtime() as db:
        assert [row.id for row in await AgentInboxRepository(db).pending_batch(limit=1)] == [available["inbox_id"]]
    await service.scan_inbox_events()
    async with inbox_runtime() as db:
        retired = await db.get(AgentInbox, first.id)
        assert (retired.content, retired.input_id) == ("注销前已收到", None)
        delivered = await db.get(AgentInbox, available["inbox_id"])
        assert (await db.get(AgentInput, delivered.input_id)).external_id == delivered.id


async def test_scan_skips_locked_receiver_and_delivers_to_other_assistant(inbox_runtime, monkeypatch):
    """首条遇锁时延后同一接收方的后续事件，其他助理照常投递。"""
    factory = inbox_runtime
    first = await receive(factory)
    second = await receive(factory)
    async with factory() as db:
        user, session = await _create_receiver(db, "available-user")
        db.add(
            AgentInbox(id="available-event", uid=user.uid, thread_id=session.thread_id, source="github", title="新事项", content="已收到")
        )
        await db.commit()

    async with factory() as holder:
        await SessionRepository(holder).lock_session_by_thread_id("input-thread")
        dispatch = service.dispatch_inbox_event

        async def release_after_first(db, inbox_id, **kwargs):
            """第一条真实 SKIP LOCKED 返回后释放锁，让后到事件有机会抢先。"""
            result = await dispatch(db, inbox_id, **kwargs)
            if inbox_id == first["inbox_id"]:
                await holder.rollback()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(service, "dispatch_inbox_event", release_after_first)
            await asyncio.wait_for(service.scan_inbox_events(), timeout=3)
        async with factory() as db:
            assert (await db.get(AgentInbox, first["inbox_id"])).input_id is None
            assert (await db.get(AgentInbox, second["inbox_id"])).input_id is None
            assert (await db.get(AgentInbox, "available-event")).input_id
    await service.scan_inbox_events()
    await service.scan_inbox_events()
    async with factory() as db:
        ordered = select(AgentInput.external_id).where(AgentInput.thread_id == "input-thread").order_by(AgentInput.received_seq)
        assert list(await db.scalars(ordered)) == [first["inbox_id"], second["inbox_id"]]


async def test_consumed_event_reports_own_run_and_waitpoint(inbox_runtime):
    """从领取到执行和人工等待，列表读取已消费事件所属 Run；后续等待不能污染历史。"""
    factory = inbox_runtime
    row = await receive(factory)
    input_id = await deliver(factory, row["inbox_id"])
    async with factory() as db:
        receiver = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        run_id = await scheduler.claim_next_input(db=db, agent_session=receiver)
        await db.commit()

        async def view():
            """用独立请求会话读取上次提交的收件状态。"""
            async with factory() as reader:
                [result] = (await service.assistant_inbox(reader, uid=SCOPE.uid))["events"]
                assert result["input_id"] == input_id and result["input_status"] == "consumed"
                assert result["current_run_id"] == run_id
                return result

        pending = await view()
        assert (pending["execution_status"], pending["run_status"]) == ("running", "pending")
        run, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="inbox-worker", lease_seconds=60)
        assert acquired
        await db.commit()
        assert (await view())["run_status"] == "running"
        turn = await db.get(AgentTurn, run.turn_id)
        run.status, turn.status = "interrupted", "waiting"
        for kind in ("answer", "approval", "cooperation"):
            turn.waitpoint = {"kind": kind}
            await db.commit()
            waiting = await view()
            assert (waiting["turn_id"], waiting["execution_status"], waiting["run_status"]) == (turn.id, "waiting", "interrupted")
            assert waiting["waiting_for"] == kind

        run.status = turn.status = "completed"
        turn.waitpoint, turn.result_run_id = None, run.id
        await db.flush()
        db.add(AgentTurn(id="neighbor", thread_id="input-thread", uid=SCOPE.uid, status="waiting", waitpoint={"kind": "answer"}))
        await db.commit()
        completed = await view()
        assert completed["result_run_id"] == run.id and completed["waiting_for"] is None


@pytest.mark.parametrize("personal_key", [False, True])
async def test_personal_run_inbox_delivery_requires_owned_lease_and_replays(inbox_runtime, personal_key):
    """从实际租约派生收件人，工具重试保留唯一收件。"""
    from yuxi.shared.errors import PermissionDeniedError

    run = await start_input_run(inbox_runtime)
    identity = dict(uid=SCOPE.uid, thread_id=run.thread_id, run_id=run.id, worker_id="owner", call_id="inbox")
    async with inbox_runtime() as db:
        with pytest.raises(PermissionDeniedError, match="当前运行无权"):
            await service.receive_run_inbox_event(db, **{**identity, "worker_id": "wrong"}, title="拒绝", content="跨 worker")
        if personal_key:
            owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
            key = APIKey(
                name="本人 Key",
                key_hash="test-inbox-key-hash",
                key_prefix="fixture",
                user_id=owner.id,
                created_by=owner.uid,
                access_level="agents",
                is_enabled=False,
            )
            db.add(key)
            await db.flush()
            (await db.get(AgentRun, run.id)).api_key_id = key.id
            await db.commit()
            with pytest.raises(PermissionDeniedError, match="当前运行无权"):
                await service.receive_run_inbox_event(db, **identity, title="停用后不接收", content="拒绝")
            key.is_enabled = True
            await db.commit()
        await service.receive_run_inbox_event(db, **identity, title="任务完成", content="结果")
        await service.receive_run_inbox_event(db, **identity, title="重复投递", content="重试")
    async with inbox_runtime() as db:
        [row] = (await db.scalars(select(AgentInbox))).all()
        assert (row.uid, row.source, row.title, row.content) == (SCOPE.uid, "agent", "任务完成", "结果")
        receipt_id = row.id
        original = await db.scalar(select(AgentInput).where(AgentInput.turn_id == run.turn_id))
        original.source = "assistant_inbox"
        await db.commit()
        with pytest.raises(PermissionDeniedError, match="当前运行无权"):
            await service.receive_run_inbox_event(db, **{**identity, "call_id": "recursive"}, title="循环", content="拒绝")
        assert await db.scalar(select(AgentInbox.id)) == receipt_id
