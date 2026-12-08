"""用户定时 Agent 的真实 PostgreSQL 并发与历史语义。"""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import yuxi.modules.agents.services.scheduled_tasks as service
from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from yuxi.modules.agents.input_messages import build_chat_input_message, serialize_input_message
from yuxi.modules.agents.models.cooperation import CooperationEvent, CooperationRuntime
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.scheduled_tasks import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.input_receipt import AgentInputReceiptRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.scheduled_tasks import ScheduledAgentRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.services.inputs import accept_message
from yuxi.modules.agents.services.scheduled_tasks import _claim_due_run, _create_run_record
from yuxi.modules.agents.services.scheduler import recover_pending_dispatches
from yuxi.modules.identity.models import Department, User
from yuxi.modules.workspace.models import Project
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.integration, pytest.mark.self_managed_resources]
pytest_plugins = ["test.integration.services.agent_input_fixtures"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["this_session", "new_once"])
@pytest.mark.parametrize(
    ("trigger", "blocked_by"), [("scheduled", "answer"), ("manual", "approval"), ("scheduled", "paused"), ("manual", "tree")]
)
async def test_existing_session_defers_until_recovery_and_preserves_the_trigger(sessions, monkeypatch, trigger, blocked_by, target):
    """等待期间不接收背景输入，恢复后对原根会话准确投递一次。"""
    clock = datetime(2026, 11, 28, 10, 2, tzinfo=UTC)
    triggered_at = clock - timedelta(minutes=2)
    monkeypatch.setattr(service, "utc_now", lambda: clock)
    waiting_run = await start_input_run(sessions) if blocked_by in {"answer", "approval"} else None
    async with sessions() as db:
        occurrence = await _seed_bound_occurrence(db, trigger=trigger, scheduled_for=triggered_at, target=target)
        thread = await db.scalar(select(Session).where(Session.thread_id == occurrence.thread_id))
        thread.queue_paused = blocked_by == "paused"
        if blocked_by == "tree":
            db.add(CooperationRuntime(tree_root_thread_id=thread.thread_id, stopped=True))
        if waiting_run is not None:
            turn = await db.get(AgentTurn, waiting_run.turn_id)
            run = await db.get(AgentRun, waiting_run.id)
            turn.status = "waiting"
            turn.waitpoint = {"id": "wait-original", "kind": blocked_by, "run_id": run.id}
            run.status = "interrupted"
            run.finished_at = clock
        await db.commit()
        occurrence_id = occurrence.id

    summary = await service.dispatch_scheduled_run(scheduled_run_id=occurrence_id)
    assert summary["status"] == "dispatching" and summary["input_id"] is None
    assert summary["session_available"] is False
    assert "等待" in summary["error_message"]
    async with sessions() as db:
        record = await db.get(ScheduledAgentRun, occurrence_id)
        assert record.retry_after > clock
        assert record.dispatch_failures == 0
        assert await db.scalar(select(AgentInput.id).where(AgentInput.external_id == occurrence_id)) is None
        thread = await db.scalar(select(Session).where(Session.thread_id == record.thread_id))
        assert thread.queue_paused == (blocked_by == "paused")
        if waiting_run is not None:
            turn = await db.get(AgentTurn, waiting_run.turn_id)
            assert (turn.status, turn.waitpoint["kind"], turn.current_run_id) == ("waiting", blocked_by, waiting_run.id)
            turn.status, turn.waitpoint, turn.finished_at = "completed", None, clock
        if blocked_by == "tree":
            runtime = await db.get(CooperationRuntime, record.thread_id)
            assert runtime.stopped
            runtime.stopped = False
        thread.queue_paused = False
        job = await db.get(ScheduledAgentJob, record.job_id)
        job.name, job.prompt = "新名称", "编辑后的指令"
        await db.commit()

    # 恢复器会在重试时间前让出名额，随后只提交一次。
    assert await service.recover_scheduled_dispatches(limit=1) == 0
    clock += timedelta(minutes=1)
    assert await service.recover_scheduled_dispatches(limit=1) == 1
    assert await service.recover_scheduled_dispatches(limit=1) == 0
    async with sessions() as db:
        record = await db.get(ScheduledAgentRun, occurrence_id)
        [item] = (await db.scalars(select(AgentInput).where(AgentInput.external_id == occurrence_id))).all()
        assert (record.status, record.input_id, record.retry_after, record.error_message) == ("submitted", item.id, None, None)
        assert (item.uid, item.thread_id, item.app_id, item.api_key_id) == (SCOPE.uid, "input-thread", None, None)
        assert (item.kind, item.source, item.channel, item.status) == ("follow_up", "scheduled_agent", "worker", "consumed")
        assert item.resumes_queue is False
        assert item.origin_metadata == {
            "scheduled_job_id": record.job_id,
            "scheduled_run_id": occurrence_id,
            "trigger": trigger,
            "scheduled_for": "2026-11-28T10:00:00Z",
        }
        message = await db.scalar(select(Message).where(Message.source_input_id == item.id))
        reason = "页面手动触发" if trigger == "manual" else "按计划触发"
        assert message.content == (f"[定时任务触发]\n触发原因：{reason}\n触发时间：2026-11-28T10:00:00Z\n任务名称：原名称\n\n原指令")
        run = await db.get(AgentRun, item.consumed_run_id)
        assert (run.thread_id, run.source, run.origin_metadata) == ("input-thread", "scheduled_agent", item.origin_metadata)
        if waiting_run is not None:
            assert (await db.get(AgentTurn, waiting_run.turn_id)).status == "completed"
            assert item.turn_id != waiting_run.turn_id
        assert await db.scalar(select(func.count()).select_from(Session)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["this_session", "new_once"])
async def test_existing_session_acceptance_is_atomic_under_retry(sessions, target, monkeypatch):
    """回填失败连同 Input 和回执回滚，重试期限到达后并发重投只消费一次。"""
    clock = utc_now()
    monkeypatch.setattr(service, "utc_now", lambda: clock)
    request_id = "schedule-binding-retry"
    job_id = "existing-session-job"
    record_id = service.build_stable_id("scheduled-run", f"{SCOPE.uid}:manual:{request_id}")
    async with sessions() as db:
        record = await _seed_bound_occurrence(db, trigger="manual", scheduled_for=clock, target=target, job_id=job_id)
        record.id = record_id
        thread = await db.scalar(select(Session).where(Session.thread_id == record.thread_id))
        thread.queue_paused = False
        await db.execute(
            text("""
            CREATE FUNCTION reject_schedule_binding() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'reject_schedule_binding'; END $$
        """)
        )
        await db.execute(
            text(f"""
            CREATE TRIGGER reject_schedule_binding BEFORE UPDATE ON {ScheduledAgentRun.__tablename__}
            FOR EACH ROW WHEN (OLD.input_id IS NULL AND NEW.input_id IS NOT NULL)
            EXECUTE FUNCTION reject_schedule_binding()
        """)
        )
        await db.commit()

    settled_under_job_lock = False
    original_commit = AsyncSession.commit

    async def observe_settlement(db):
        """在写入退避的提交点用另一连接核对派发入口仍被锁住。"""
        nonlocal settled_under_job_lock
        if any(isinstance(row, ScheduledAgentRun) and row.id == record_id and row.dispatch_failures == 1 for row in db.dirty):
            async with sessions() as contender:
                with pytest.raises(DBAPIError) as locked:
                    await contender.get(ScheduledAgentJob, job_id, with_for_update={"nowait": True})
                assert locked.value.orig.sqlstate == "55P03"
            settled_under_job_lock = True
        await original_commit(db)

    monkeypatch.setattr(AsyncSession, "commit", observe_settlement)
    with pytest.raises(DBAPIError, match="reject_schedule_binding"):
        await service.dispatch_scheduled_run(scheduled_run_id=record_id)
    assert settled_under_job_lock

    inputs = select(AgentInput).where(AgentInput.external_id == record_id)
    receipts = select(AgentInputReceipt).where(AgentInputReceipt.idempotency_key == record_id)
    async with sessions() as db:
        record = await db.get(ScheduledAgentRun, record_id)
        assert record.status == "dispatching" and record.input_id is None
        assert (await db.scalars(inputs)).all() == []
        assert (await db.scalars(receipts)).all() == []
        await db.execute(text(f"DROP TRIGGER reject_schedule_binding ON {ScheduledAgentRun.__tablename__}"))
        await db.commit()

    async def replay():
        """使用原请求 ID 重放页面运行意图。"""
        async with sessions() as db:
            user = await db.scalar(select(User).where(User.uid == SCOPE.uid))
            return await service.run_scheduled_job_now(job_id=job_id, request_id=request_id, user=user, db=db)

    early = await replay()
    assert (early["status"], early["input_id"]) == ("dispatching", None)
    async with sessions() as db:
        pending = await db.get(ScheduledAgentRun, record_id)
        assert pending.dispatch_failures == 1
        assert pending.retry_after == clock + timedelta(seconds=30)
        assert (await db.scalars(inputs)).all() == []
        assert (await db.scalars(receipts)).all() == []

    clock += timedelta(seconds=30)
    results = await asyncio.gather(replay(), replay())
    async with sessions() as db:
        item = (await db.scalars(inputs)).one()
        receipt = (await db.scalars(receipts)).one()
        record = await db.get(ScheduledAgentRun, record_id)
        assert record.status == "submitted" and record.retry_after is None
        assert record.input_id == receipt.input_id == item.id
        assert all(result["input_id"] == item.id for result in results)
        assert item.thread_id == receipt.thread_id == record.thread_id == "input-thread"
        message = (await db.scalars(select(Message).where(Message.source_input_id == item.id))).one()
        assert message.run_id == item.consumed_run_id and item.status == "consumed"


@pytest.mark.asyncio
async def test_existing_session_recovers_input_after_commit_before_dispatch(sessions, monkeypatch):
    """接收提交后中断时，通用队列恢复器消费已绑定的同一条 Input。"""
    async with sessions() as db:
        record = await _seed_bound_occurrence(db, trigger="manual", scheduled_for=utc_now())
        thread = await db.scalar(select(Session).where(Session.thread_id == record.thread_id))
        thread.queue_paused = False
        await db.commit()
        record_id = record.id

    async def interrupt(**kwargs):
        """模拟 worker 在通知队列之前被取消。"""
        raise asyncio.CancelledError

    monkeypatch.setattr(service, "dispatch_next_input", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await service.dispatch_scheduled_run(scheduled_run_id=record_id)

    async with sessions() as db:
        record = await db.get(ScheduledAgentRun, record_id)
        receipt = (await db.scalars(select(AgentInputReceipt).where(AgentInputReceipt.idempotency_key == record_id))).one()
        item = await db.get(AgentInput, receipt.input_id)
        assert record.status == "submitted" and record.input_id == item.id
        assert item.status == "pending" and item.consumed_run_id is None

    replay = await service.dispatch_scheduled_run(scheduled_run_id=record_id)
    assert replay["input_id"] == item.id
    await recover_pending_dispatches()
    async with sessions() as db:
        recovered = (await db.scalars(select(AgentInput).where(AgentInput.external_id == record_id))).one()
        message = (await db.scalars(select(Message).where(Message.source_input_id == recovered.id))).one()
        assert recovered.id == item.id and recovered.status == "consumed"
        assert recovered.consumed_run_id == message.run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["this_session", "new_once"])
async def test_legacy_append_receipt_survives_job_pause(sessions, target):
    """旧版追加已提交而触发尚未关联，停用任务后仍认领原输入。"""
    async with sessions() as db:
        record = await _seed_bound_occurrence(db, trigger="scheduled", scheduled_for=utc_now(), target=target)
        thread = await db.scalar(select(Session).where(Session.thread_id == record.thread_id))
        thread.queue_paused = False
        accepted = await accept_message(
            db=db,
            scope=SCOPE,
            thread_id=thread.thread_id,
            idempotency_key=record.id,
            mode="follow_up",
            messages=[build_chat_input_message(record.prompt)],
            source="scheduled_agent",
            channel="worker",
            external_id=record.id,
        )
        job = await db.get(ScheduledAgentJob, record.job_id)
        job.enabled = False
        await db.commit()
        record_id = record.id

    result = await service.dispatch_scheduled_run(scheduled_run_id=record_id)
    async with sessions() as db:
        record = await db.get(ScheduledAgentRun, record_id)
        item = (await db.scalars(select(AgentInput).where(AgentInput.external_id == record_id))).one()
        receipt = (await db.scalars(select(AgentInputReceipt).where(AgentInputReceipt.idempotency_key == record_id))).one()
        assert receipt.event_type == "agent.session.input.message"
        assert accepted["input_id"] == result["input_id"] == record.input_id == receipt.input_id == item.id
        assert record.status == "submitted" and record.error_message is None


@pytest.mark.asyncio
async def test_existing_session_rejects_receipt_owned_by_another_command(sessions):
    """其他命令占用相同幂等键时，定时投递保留原回执且不写入 Input。"""
    async with sessions() as db:
        record = await _seed_bound_occurrence(db, trigger="manual", scheduled_for=utc_now())
        thread = await db.scalar(select(Session).where(Session.thread_id == record.thread_id))
        thread.queue_paused = False
        receipt = await AgentInputReceiptRepository(db).create(
            receipt_id="other-command",
            uid=SCOPE.uid,
            app_id=None,
            thread_id=thread.thread_id,
            idempotency_key=record.id,
            event_type="yuxi.session.input.continue",
            intent_hash="other",
        )
        await db.commit()
    result = await service.dispatch_scheduled_run(scheduled_run_id=record.id)
    assert result["status"] == "failed" and "幂等键" in result["error_message"]
    async with sessions() as db:
        assert (await db.get(ScheduledAgentRun, record.id)).input_id is None
        assert (await db.get(AgentInputReceipt, receipt.id)).event_type == "yuxi.session.input.continue"
        assert await db.scalar(select(AgentInput.id).where(AgentInput.external_id == record.id)) is None


@pytest.mark.asyncio
async def test_archived_dedicated_session_is_replaced(sessions):
    """专属会话归档后，后续触发创建并绑定另一专属会话。"""
    async with sessions() as db:
        occurrence = await _seed_bound_occurrence(db, trigger="scheduled", scheduled_for=utc_now(), target="new_once")
        old_thread = await db.scalar(select(Session).where(Session.thread_id == occurrence.thread_id))
        old_thread.status = "archived"
        await db.commit()

    summary = await service.dispatch_scheduled_run(scheduled_run_id=occurrence.id)
    assert summary["thread_id"] != old_thread.thread_id
    async with sessions() as db:
        record = await db.get(ScheduledAgentRun, occurrence.id)
        job = await db.get(ScheduledAgentJob, record.job_id)
        item = await db.get(AgentInput, record.input_id)
        assert record.status == "submitted" and record.retry_after is None
        assert item.kind == "follow_up"
        assert item.thread_id == record.thread_id == job.reuse_thread_id == summary["thread_id"]
        assert (await db.get(Session, old_thread.id)).status == "archived"
        assert await db.scalar(select(func.count()).select_from(Session)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["archived", "agent", "agent_binding", "app", "project", "workdir", "owner", "member"])
async def test_this_session_dispatch_rechecks_exact_root_binding(sessions, invalid):
    """绑定在领取后失效时，执行失败且不产生输入或替代会话。"""
    async with sessions() as db:
        occurrence = await _seed_bound_occurrence(db, trigger="scheduled", scheduled_for=utc_now())
        thread = await db.scalar(select(Session).where(Session.thread_id == occurrence.thread_id))
        if invalid == "archived":
            thread.status = "archived"
        elif invalid == "agent":
            agent = await db.scalar(select(Agent).where(Agent.slug == thread.agent_id))
            agent.created_by = "another-user"
        elif invalid == "agent_binding":
            thread.agent_id = "another-agent"
        elif invalid == "app":
            thread.app_id = "another-app"
        elif invalid == "project":
            project = await db.get(Project, thread.project_id)
            project.status = "deleted"
        elif invalid == "workdir":
            thread.queue_paused = False
            project = await db.get(Project, thread.project_id)
            project.workdir_path = "projects/missing-workdir"
        elif invalid == "owner":
            owner = await db.scalar(select(User).where(User.uid == thread.uid))
            owner.department_id = None
        else:
            child = await _add_schedule_test_child(db, thread)
            occurrence.thread_id = child.thread_id
        await db.commit()

    summary = await service.dispatch_scheduled_run(scheduled_run_id=occurrence.id)
    assert summary["status"] == "failed" and summary["input_id"] is None
    assert summary["thread_id"] == occurrence.thread_id
    if invalid == "workdir":
        assert "工作目录已不存在或不可访问" in summary["error_message"]
    async with sessions() as db:
        assert (await db.get(ScheduledAgentRun, occurrence.id)).status == "dispatch_failed"
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 0
        assert await db.scalar(select(func.count()).select_from(AgentInputReceipt)) == 0
        assert await db.scalar(select(func.count()).select_from(Session)) == (2 if invalid == "member" else 1)


@pytest.mark.asyncio
async def test_scheduled_retry_leaves_a_batch_slot_and_follows_existing_fifo(sessions, monkeypatch):
    """旧触发暂缓时可补交其他意图，协作等待只增加 FIFO 待办。"""
    clock = datetime(2026, 11, 28, 10, 2, tzinfo=UTC)
    monkeypatch.setattr(service, "utc_now", lambda: clock)
    active = await start_input_run(sessions)
    async with sessions() as db:
        older = await _seed_bound_occurrence(db, trigger="scheduled", scheduled_for=clock - timedelta(minutes=2))
        turn = await db.get(AgentTurn, active.turn_id)
        turn.status = "waiting"
        turn.waitpoint = {"id": "wait", "kind": "answer", "run_id": active.id}
        await db.commit()

    assert (await service.dispatch_scheduled_run(scheduled_run_id=older.id))["status"] == "dispatching"
    async with sessions() as db:
        newer = await _seed_bound_occurrence(
            db, trigger="scheduled", scheduled_for=clock - timedelta(minutes=1), job_id="another-session-job"
        )
        turn = await db.get(AgentTurn, active.turn_id)
        turn.waitpoint = {"id": "wait", "kind": "cooperation", "run_id": active.id}
        await db.commit()
        ordinary = await accept_message(
            db=db,
            scope=SCOPE,
            thread_id=older.thread_id,
            idempotency_key="earlier-user-input",
            mode="follow_up",
            messages=[build_chat_input_message("先提交的待办")],
        )

    assert await service.recover_scheduled_dispatches(limit=1) == 1
    async with sessions() as db:
        assert (await db.get(ScheduledAgentRun, older.id)).status == "dispatching"
        assert (await db.get(ScheduledAgentRun, newer.id)).status == "submitted"

    clock += timedelta(minutes=1)
    assert await service.recover_scheduled_dispatches(limit=1) == 1
    async with sessions() as db:
        pending = (await db.scalars(select(AgentInput).where(AgentInput.status == "pending").order_by(AgentInput.received_seq))).all()
        assert [(item.kind, item.external_id) for item in pending] == [
            ("follow_up", None),
            ("follow_up", newer.id),
            ("follow_up", older.id),
        ]
        assert pending[0].id == ordinary["input_id"]
        turn = await db.get(AgentTurn, active.turn_id)
        assert (turn.status, turn.current_run_id, turn.waitpoint["kind"]) == ("waiting", active.id, "cooperation")


@pytest.mark.asyncio
async def test_scheduled_input_does_not_report_user_intervention(sessions):
    """同一接收边界区分后台输入和真实用户提交。"""
    async with sessions() as db:
        root = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        child = await _add_schedule_test_child(db, root)
        await db.commit()
        for source in ("scheduled_agent", "public_api"):
            await accept_message(
                db=db,
                scope=SCOPE,
                thread_id=child.thread_id,
                idempotency_key=f"test-origin-{source}",
                mode="follow_up",
                source=source,
                messages=[build_chat_input_message(source)],
            )
            events = (await db.scalars(select(CooperationEvent).where(CooperationEvent.kind == "user_intervention"))).all()
            if source == "scheduled_agent":
                assert child.queue_paused and events == []
            else:
                [event] = events
                assert event.sender_thread_id == child.thread_id and event.recipient_thread_id == root.thread_id
                assert event.payload == {"action": "follow_up"}


async def _seed_bound_occurrence(db, *, trigger, scheduled_for, target="this_session", job_id="existing-session-job"):
    """准备个人根会话上的触发快照，复用时先保存专属会话的接收历史。"""
    owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
    if owner.department_id is None:
        dept = Department(name="计划测试部门")
        db.add(dept)
        await db.flush()
        owner.department_id = dept.id
    thread = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
    repo = ScheduledAgentRepository(db)
    job = await repo.add_job(
        ScheduledAgentJob(
            id=job_id,
            uid=owner.uid,
            target=target,
            reuse_thread_id=thread.thread_id,
            creation_request_id=job_id,
            creation_intent_hash="0" * 64,
            project_id=thread.project_id,
            agent_slug=thread.agent_id,
            name="原名称",
            prompt="原指令",
            tool_approval_mode="default",
            cron_expression="* * * * *",
            timezone="UTC",
            enabled=True,
            next_run_at=scheduled_for,
        )
    )
    if target == "new_once":
        previous = await _create_run_record(
            repo=repo, job=job, trigger="scheduled", occurrence_key="previous", scheduled_for=scheduled_for - timedelta(days=1)
        )
        input_repo = AgentInputRepository(db)
        previous_input = await input_repo.create(
            input_id="previous-input",
            thread_id=thread.thread_id,
            uid=owner.uid,
            app_id=None,
            agent_slug=thread.agent_id,
            kind="follow_up",
            messages=[serialize_input_message(build_chat_input_message("以前收到的指令"))],
            source="scheduled_agent",
            channel="worker",
            external_id=previous.id,
        )
        await input_repo.cancel(previous_input)
        await AgentInputReceiptRepository(db).create(
            receipt_id="previous-receipt",
            idempotency_key=previous.id,
            thread_id=thread.thread_id,
            uid=owner.uid,
            app_id=None,
            event_type="yuxi.session.create",
            intent_hash="previous",
            input_id=previous_input.id,
        )
        previous.status, previous.input_id = "submitted", previous_input.id
        await db.flush()
    occurrence = await _create_run_record(repo=repo, job=job, trigger=trigger, occurrence_key=trigger, scheduled_for=scheduled_for)
    occurrence.created_at = scheduled_for
    return occurrence


async def _add_schedule_test_child(db, root):
    """准备所属同一 Project 的协作成员。"""
    child = Session(
        thread_id="input-child",
        uid=root.uid,
        agent_id=root.agent_id,
        project_id=root.project_id,
        tree_root_thread_id=root.thread_id,
        parent_thread_id=root.thread_id,
        cooperation_path="/root/member",
        cooperation_name="member",
        config_snapshot=root.config_snapshot,
        queue_paused=True,
    )
    db.add(child)
    await db.flush()
    return child


@pytest.mark.asyncio
async def test_claim_concurrency_coalesce_and_soft_delete_history():
    """并发只领取一次，misfire 合并且软删除保留执行记录。"""
    database_url = os.environ["POSTGRES_URL"]
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    uid = f"scheduled-user-{uuid.uuid4()}"
    project_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    now = utc_now()

    try:
        async with session_factory() as db:
            db.add(User(username=uid, uid=uid, password_hash="test", role="user"))
            await db.flush()
            db.add(
                Project(
                    id=project_id,
                    uid=uid,
                    name="Scheduled Project",
                    selection_status="selectable",
                    workdir_path=f"projects/{project_id}",
                    directory_mode="managed",
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentJob(
                    id=job_id,
                    uid=uid,
                    creation_request_id=f"test-create-{job_id}",
                    creation_intent_hash="0" * 64,
                    project_id=project_id,
                    agent_slug="chatbot",
                    name="Scheduled Job",
                    prompt="hello",
                    tool_approval_mode="always_trust",
                    cron_expression="* * * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=now - timedelta(minutes=10),
                )
            )
            await db.commit()

        async def claim():
            async with session_factory() as db:
                run = await _claim_due_run(db=db, now=now)
                return run.id if run else None

        claimed = await asyncio.gather(claim(), claim())
        assert sum(item is not None for item in claimed) == 1

        async with session_factory() as db:
            repo = ScheduledAgentRepository(db)
            job = await repo.get_job(job_id, uid, lock=True)
            runs = list((await db.execute(select(ScheduledAgentRun).where(ScheduledAgentRun.job_id == job_id))).scalars())
            assert len(runs) == 1
            scheduled_run = runs[0]
            assert scheduled_run.thread_id
            assert job.next_run_at > now

            agent_session = Session(
                thread_id=scheduled_run.thread_id,
                uid=uid,
                agent_id="chatbot",
                project_id=project_id,
            )
            db.add(agent_session)
            await db.flush()
            input_repo = AgentInputRepository(db)
            scheduled_run.input_id = str(uuid.uuid4())
            input_item = await input_repo.create(
                input_id=scheduled_run.input_id,
                thread_id=scheduled_run.thread_id,
                uid=uid,
                app_id=None,
                agent_slug="chatbot",
                kind="follow_up",
                messages=[serialize_input_message(build_chat_input_message("hello"))],
                source="scheduled_agent",
                channel="worker",
            )
            await AgentInputReceiptRepository(db).create(
                receipt_id=f"receipt-{uuid.uuid4()}",
                idempotency_key=scheduled_run.id,
                uid=uid,
                app_id=None,
                thread_id=scheduled_run.thread_id,
                event_type="message",
                intent_hash="scheduled",
                input_id=input_item.id,
            )
            scheduled_run.status = "submitted"
            await db.flush()
            assert await repo.has_active_run(job_id) is True

            manual_now = utc_now()
            manual = await _create_run_record(
                repo=repo,
                job=job,
                trigger="manual",
                occurrence_key=f"manual:{uuid.uuid4()}",
                scheduled_for=manual_now,
            )
            assert manual.status == "skipped"

            turn = await AgentTurnRepository(db).create(
                turn_id=f"turn-{uuid.uuid4()}", thread_id=scheduled_run.thread_id, uid=uid, app_id=None
            )
            agent_run = await AgentRunRepository(db).create_run(
                run_id=f"run-{uuid.uuid4()}",
                thread_id=scheduled_run.thread_id,
                agent_slug="chatbot",
                uid=uid,
                turn_id=turn.id,
                input_payload={},
                source="scheduled_agent",
                channel="worker",
                session_record_id=agent_session.id,
            )
            await AgentTurnRepository(db).set_current(turn, run_id=agent_run.id)
            [message] = await input_repo.consume(inputs=[input_item], turn_id=turn.id, run_id=agent_run.id)
            agent_run.input_message_id = message.id
            agent_run.status = "running"
            assert await repo.has_active_run(job_id) is True

            agent_run.status = "completed"
            agent_run.finished_at = now
            await db.flush()
            await AgentTurnRepository(db).set_terminal(turn, status="completed", result_run_id=agent_run.id)
            assert await repo.has_active_run(job_id) is False

            await repo.delete_job(job)
            await db.commit()
            manual_id = manual.id

        async with session_factory() as db:
            repo = ScheduledAgentRepository(db)
            assert await repo.get_job(job_id, uid) is None
            deleted_job = await db.get(ScheduledAgentJob, job_id)
            assert deleted_job is not None and deleted_job.deleted_at is not None
            assert await repo.get_run(manual_id) is not None
            stored_input, _, stored_run = await repo.get_execution(scheduled_run.input_id)
            assert (stored_input.id, stored_run.id) == (input_item.id, agent_run.id)
            assert await repo.list_run_history(job_id, uid, limit=10, offset=0) == ([], 0)
    finally:
        async with session_factory() as db:
            await db.execute(delete(ScheduledAgentRun).where(ScheduledAgentRun.job_id == job_id))
            await db.execute(update(AgentTurn).where(AgentTurn.uid == uid).values(current_run_id=None, result_run_id=None))
            await db.execute(delete(AgentInputReceipt).where(AgentInputReceipt.uid == uid))
            await db.execute(delete(Message).where(Message.session_record_id.in_(select(Session.id).where(Session.uid == uid))))

            await db.execute(delete(AgentInput).where(AgentInput.uid == uid))
            await db.execute(delete(AgentRun).where(AgentRun.uid == uid))
            await db.execute(delete(AgentTurn).where(AgentTurn.uid == uid))
            await db.execute(delete(Session).where(Session.uid == uid))
            await db.execute(delete(ScheduledAgentJob).where(ScheduledAgentJob.id == job_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(User).where(User.uid == uid))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_user_job_is_not_claimed():
    """软删除用户的任务不能继续产生后台副作用。"""
    database_url = os.environ["POSTGRES_URL"]
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    uid = f"scheduled-deleted-{uuid.uuid4()}"
    project_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    try:
        async with session_factory() as db:
            db.add(User(username=uid, uid=uid, password_hash="test", role="user", is_deleted=1))
            await db.flush()
            db.add(
                Project(
                    id=project_id,
                    uid=uid,
                    name="Deleted User Project",
                    selection_status="selectable",
                    workdir_path=f"projects/{project_id}",
                    directory_mode="managed",
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentJob(
                    id=job_id,
                    uid=uid,
                    creation_request_id=f"test-create-{job_id}",
                    creation_intent_hash="0" * 64,
                    project_id=project_id,
                    agent_slug="chatbot",
                    name="Deleted User Job",
                    prompt="hello",
                    tool_approval_mode="always_trust",
                    cron_expression="* * * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=utc_now() - timedelta(minutes=1),
                )
            )
            await db.commit()

        async with session_factory() as db:
            assert await ScheduledAgentRepository(db).claim_due_job(now=utc_now()) is None
    finally:
        async with session_factory() as db:
            await db.execute(delete(ScheduledAgentJob).where(ScheduledAgentJob.id == job_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(User).where(User.uid == uid))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["before", "after_pause", "after_delete", "lost_response"])
async def test_transient_dispatch_failure_is_recovered_exactly_once(monkeypatch, interruption):
    """Input 接收前的瞬时失败保留定时意图，恢复后只接收一次。"""
    database_url = os.environ["POSTGRES_URL"]
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    uid = f"scheduled-recovery-{uuid.uuid4()}"
    project_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    scheduled_run_id = f"scheduled-run-{uuid.uuid4()}"
    input_id = f"input-{uuid.uuid4()}"
    thread_id = f"thread-{uuid.uuid4()}"
    calls = 0
    clock = utc_now()
    monkeypatch.setattr(service, "utc_now", lambda: clock)

    async def accept_project(project_id_arg, user, db):
        del db
        assert (project_id_arg, user.uid) == (project_id, uid)

    async def accept_agent(agent_slug, user, db, *, lock):
        del db
        assert lock
        assert (agent_slug, user.uid) == ("chatbot", uid)

    class WorkerStopped(BaseException):
        """模拟进程在接收事务提交后退出。"""

    async def fail_once_then_persist(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1 and interruption == "before":
            raise RuntimeError("temporary database interruption")
        db = kwargs["db"]
        scope = kwargs["scope"]
        assert (scope.uid, kwargs["agent_slug"], kwargs["thread_id"]) == (uid, "chatbot", thread_id)
        assert kwargs["idempotency_key"] == scheduled_run_id
        agent_session = Session(
            thread_id=thread_id,
            uid=uid,
            agent_id="chatbot",
            title=kwargs["title"],
            project_id=project_id,
        )
        db.add(agent_session)
        await db.flush()
        input_item = await AgentInputRepository(db).create(
            input_id=input_id,
            thread_id=thread_id,
            uid=uid,
            app_id=None,
            agent_slug="chatbot",
            kind="follow_up",
            source="scheduled_agent",
            external_id=scheduled_run_id,
            channel="worker",
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        )
        await AgentInputReceiptRepository(db).create(
            receipt_id=f"receipt-{uuid.uuid4()}",
            idempotency_key=scheduled_run_id,
            uid=uid,
            app_id=None,
            thread_id=thread_id,
            event_type="yuxi.session.create",
            intent_hash="scheduled",
            input_id=input_item.id,
        )
        await db.commit()
        if interruption in {"after_pause", "after_delete"}:
            raise WorkerStopped()
        if interruption == "lost_response":
            raise RuntimeError("response lost")
        return {"input_id": input_id, "status": "queued"}

    monkeypatch.setattr(service, "_validate_project", accept_project)
    monkeypatch.setattr(service, "_validate_agent", accept_agent)
    monkeypatch.setattr(service, "create_thread", fail_once_then_persist)

    class ScopedManager:
        @asynccontextmanager
        async def get_async_session_context(self):
            async with session_factory() as db:
                yield db

    monkeypatch.setattr(service, "pg_manager", ScopedManager())

    try:
        async with session_factory() as db:
            db.add(User(username=uid, uid=uid, password_hash="test", role="user"))
            await db.flush()
            db.add(
                Project(
                    id=project_id,
                    uid=uid,
                    name="Recovery Project",
                    selection_status="selectable",
                    workdir_path=f"projects/{project_id}",
                    directory_mode="managed",
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentJob(
                    id=job_id,
                    uid=uid,
                    creation_request_id=f"test-create-{job_id}",
                    creation_intent_hash="0" * 64,
                    project_id=project_id,
                    agent_slug="chatbot",
                    name="Recovery Job",
                    prompt="hello",
                    tool_approval_mode="default",
                    cron_expression="0 9 * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=utc_now() + timedelta(days=1),
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentRun(
                    id=scheduled_run_id,
                    job_id=job_id,
                    thread_id=thread_id,
                    trigger="scheduled",
                    occurrence_key="scheduled:recovery",
                    scheduled_for=utc_now() - timedelta(minutes=2),
                    project_id=project_id,
                    agent_slug="chatbot",
                    session_title="Recovery Job",
                    prompt="hello",
                    tool_approval_mode="default",
                    status="dispatching",
                    created_at=utc_now() - timedelta(minutes=2),
                )
            )
            await db.commit()

        if interruption == "before":
            with pytest.raises(RuntimeError, match="temporary database interruption"):
                await service.dispatch_scheduled_run(scheduled_run_id=scheduled_run_id)
        elif interruption == "lost_response":
            result = await service.dispatch_scheduled_run(scheduled_run_id=scheduled_run_id)
            assert result["session_available"] and result["input_id"] == input_id
        else:
            with pytest.raises(WorkerStopped):
                await service.dispatch_scheduled_run(scheduled_run_id=scheduled_run_id)
            async with session_factory() as db:
                record = await db.get(ScheduledAgentRun, scheduled_run_id)
                assert record.status == "dispatching" and record.input_id is None
                job = await db.get(ScheduledAgentJob, job_id)
                job.enabled = False
                if interruption == "after_delete":
                    await ScheduledAgentRepository(db).delete_job(job)
                await db.commit()

        async def list_only_test_run(repository, *, now, before, limit=100):
            del now, before, limit
            scheduled_run = await repository.db.get(ScheduledAgentRun, scheduled_run_id)
            return [scheduled_run] if scheduled_run is not None else []

        monkeypatch.setattr(ScheduledAgentRepository, "list_dispatching_runs", list_only_test_run)
        clock += timedelta(seconds=30)
        assert await service.recover_scheduled_dispatches(limit=10) == 1

        async with session_factory() as db:
            scheduled_run = await db.get(ScheduledAgentRun, scheduled_run_id)
            inputs = list((await db.execute(select(AgentInput).where(AgentInput.id == input_id))).scalars())
            assert scheduled_run is not None and scheduled_run.status == "submitted"
            assert len(inputs) == 1
            assert scheduled_run.input_id == input_id
            assert calls == (2 if interruption == "before" else 1)
    finally:
        async with session_factory() as db:
            await db.execute(delete(AgentInputReceipt).where(AgentInputReceipt.input_id == input_id))
            await db.execute(delete(AgentInput).where(AgentInput.id == input_id))
            await db.execute(delete(Message).where(Message.session_record_id.in_(select(Session.id).where(Session.thread_id == thread_id))))
            await db.execute(delete(Session).where(Session.thread_id == thread_id))
            await db.execute(delete(ScheduledAgentRun).where(ScheduledAgentRun.id == scheduled_run_id))
            await db.execute(delete(ScheduledAgentJob).where(ScheduledAgentJob.id == job_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(User).where(User.uid == uid))
            await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.self_managed_resources
async def test_account_soft_deletion_removes_scheduled_job_history():
    """真实账号软删除必须同步移除任务定义与调度历史。"""
    database_url = os.environ["POSTGRES_URL"]
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    actor_uid = f"scheduled-admin-{uuid.uuid4()}"
    uid = f"scheduled-cascade-{uuid.uuid4()}"
    project_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    run_id = f"scheduled-run-{uuid.uuid4()}"

    try:
        async with session_factory() as db:
            db.add(User(username=uid, uid=uid, password_hash="test", role="user"))
            db.add(User(username=actor_uid, uid=actor_uid, password_hash="test", role="admin"))
            await db.flush()
            db.add(
                Project(
                    id=project_id,
                    uid=uid,
                    name="Cascade Project",
                    selection_status="selectable",
                    workdir_path=f"projects/{project_id}",
                    directory_mode="managed",
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentJob(
                    id=job_id,
                    uid=uid,
                    creation_request_id=f"test-create-{job_id}",
                    creation_intent_hash="0" * 64,
                    project_id=project_id,
                    agent_slug="chatbot",
                    name="Cascade Job",
                    prompt="hello",
                    tool_approval_mode="default",
                    cron_expression="0 9 * * *",
                    timezone="UTC",
                    enabled=False,
                    next_run_at=utc_now(),
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentRun(
                    id=run_id,
                    job_id=job_id,
                    input_id=f"input-{uuid.uuid4()}",
                    thread_id=f"thread-{uuid.uuid4()}",
                    trigger="manual",
                    occurrence_key=f"manual:{uuid.uuid4()}",
                    scheduled_for=utc_now(),
                    project_id=project_id,
                    agent_slug="chatbot",
                    session_title="Cascade Job",
                    prompt="hello",
                    tool_approval_mode="default",
                    status="failed",
                )
            )
            await db.commit()

        async with session_factory() as db:
            user = await db.scalar(select(User).where(User.uid == uid).with_for_update())
            assert user is not None
            from yuxi.modules.identity.services.users import delete_user

            actor = await db.scalar(select(User).where(User.uid == actor_uid))
            await delete_user(db, current_user=actor, user_id=user.id)

        async with session_factory() as db:
            user = await db.scalar(select(User).where(User.uid == uid))
            assert user is not None and user.is_deleted == 1
            assert await db.get(ScheduledAgentJob, job_id) is None
            assert await db.get(ScheduledAgentRun, run_id) is None
            assert await db.get(Project, project_id) is not None
    finally:
        async with session_factory() as db:
            await db.execute(delete(ScheduledAgentRun).where(ScheduledAgentRun.id == run_id))
            await db.execute(delete(ScheduledAgentJob).where(ScheduledAgentJob.id == job_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(User).where(User.uid.in_([uid, actor_uid])))
            await db.commit()
        await engine.dispose()
