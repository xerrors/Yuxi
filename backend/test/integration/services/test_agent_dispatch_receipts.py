"""用 PostgreSQL、Redis 和 ARQ 验证发布故障下的接收、领取和恢复。"""

import asyncio
import multiprocessing
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from arq import create_pool
from arq.constants import in_progress_key_prefix
from arq.jobs import Job, JobStatus
from arq.worker import Retry
from arq.worker import func as arq_func
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from test.integration.services.agent_input_fixtures import SCOPE, send_input, start_input_run
from test.integration.services.test_arq_worker_dispatch import isolated_queue as isolated_queue
from test.integration.support.postgres_schema import scoped_manager
from yuxi.api.dependencies.auth import get_db
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.public_v1.agents.auth import require_public_context
from yuxi.api.routers.public_v1.agents.events import router
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.redis import get_arq_redis_settings
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun, AgentRunAttempt, AgentRunDispatch
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.services import leases, scheduler, threads, transport, turns
from yuxi.modules.agents.services.scheduler import deliver
from yuxi.shared.errors import DomainError
from yuxi.workers.arq import YuxiWorker

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
pytest_plugins = ["test.integration.services.agent_input_fixtures"]


def _exit_during_delivery(queue_name, claim_schema):
    """保留真实 ARQ 执行标志，在 PostgreSQL 领取前或提交后退出。"""

    async def process_agent_run(ctx, run_id):
        if claim_schema:
            load_models()
            engine = create_async_engine(os.environ["POSTGRES_URL"], connect_args={"server_settings": {"search_path": claim_schema}})
            async with scoped_manager(engine).get_async_session_context() as db:
                _, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="lost", lease_seconds=120)
                assert acquired
        os._exit(17)

    async def consume():
        worker = YuxiWorker(
            functions=[arq_func(process_agent_run, name="process_agent_run", timeout=86430)],
            redis_settings=get_arq_redis_settings(),
            queue_name=queue_name,
            handle_signals=False,
        )
        await worker.async_run()

    asyncio.run(consume())


async def _recover_together(redis, barrier):
    """两个进程都读到同一条到期记录后，放行各自的数据库登记。"""

    async def publish(run_id):
        await asyncio.to_thread(barrier.wait, 20)
        return await deliver(run_id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(scheduler, "deliver", publish)
        patch.setattr(transport, "get_arq_pool", AsyncMock(return_value=redis))
        await scheduler.recover_pending_dispatches()


def _recover_in_another_process(queue_name, schema, barrier):
    """独立扫描进程使用同一测试队列和 schema，不继承主进程的连接。"""

    async def recover():
        load_models()
        engine = create_async_engine(os.environ["POSTGRES_URL"], connect_args={"server_settings": {"search_path": schema}})
        scheduler.pg_manager = scoped_manager(engine)
        redis = await create_pool(get_arq_redis_settings(), default_queue_name=queue_name)
        try:
            await _recover_together(redis, barrier)
        finally:
            await redis.aclose()
            await engine.dispose()

    asyncio.run(recover())


@pytest_asyncio.fixture
async def pending_delivery(sessions, isolated_queue, monkeypatch):
    """保留旧版投递格式，隔离测试的 PostgreSQL、ARQ 队列及 Run 临时键。"""
    redis, _, queue_name, _ = isolated_queue
    redis.default_queue_name = queue_name
    monkeypatch.setattr(scheduler, "deliver", deliver)
    monkeypatch.setattr(transport, "get_arq_pool", AsyncMock(return_value=redis))
    monkeypatch.setattr(scheduler, "RUN_RECONCILIATION_SECONDS", 1)
    run = await start_input_run(sessions, running=False)
    try:
        job = await redis.enqueue_job("process_agent_run", run.id, _job_id=f"run:{run.id}")
        yield run, job
    finally:
        keys = [key async for key in redis.scan_iter(match=f"*{run.id}*")]
        if keys:
            await redis.delete(*keys)


async def _start_deliveries(isolated_queue, consume, *, keep_result=0):
    """只启动测试队列中可领取的任务，不等待旧进程的执行标志过期。"""
    redis, _, queue_name, workers = isolated_queue
    worker = YuxiWorker(
        functions=[arq_func(consume, name="process_agent_run", keep_result=keep_result)],
        redis_pool=redis,
        queue_name=queue_name,
        handle_signals=False,
    )
    workers.append(worker)
    await worker.start_jobs(await redis.zrange(queue_name, 0, -1))
    return worker


@pytest.mark.parametrize(("attempt", "delay", "suffix"), [(1, 0, ""), (2, 30, ":1"), (4, 30, ":3")])
async def test_lost_publish_reply_keeps_one_notification_and_no_execution(sessions, isolated_queue, monkeypatch, attempt, delay, suffix):
    """ARQ 接收后断线，首投可在下一轮重试，补发保留等待时间。到期后复用原编号。"""
    redis, _, queue_name, _ = isolated_queue
    redis.default_queue_name = queue_name
    run = await start_input_run(sessions, running=False)
    monkeypatch.setattr(scheduler, "deliver", deliver)
    monkeypatch.setattr(transport, "get_arq_pool", AsyncMock(return_value=redis))
    enqueue = redis.enqueue_job
    job_id = f"run:{run.id}{suffix}"
    async with sessions.begin() as db:
        before = await db.scalar(select(func.now()))
        if attempt > 1:
            db.add(AgentRunDispatch(run_id=run.id, attempt=attempt - 1, next_check_at=before))

    async def interrupted(*args, **kwargs):
        assert await enqueue(*args, **kwargs) is not None
        raise ConnectionError("acknowledgement lost")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(redis, "enqueue_job", interrupted)
            assert not await scheduler.deliver(run.id)
        async with sessions() as db:
            assert (await db.get(AgentRun, run.id)).status == "pending"
            record = await db.get(AgentRunDispatch, run.id)
            assert (record.attempt, record.last_error_type) == (attempt, "ConnectionError")
            if delay:
                assert record.next_check_at >= before + timedelta(seconds=delay)
        retry = AsyncMock(wraps=enqueue)
        monkeypatch.setattr(redis, "enqueue_job", retry)
        if delay:
            await scheduler.recover_pending_dispatches()
            retry.assert_not_awaited()
            async with sessions.begin() as db:
                record = await db.get(AgentRunDispatch, run.id)
                record.next_check_at = await db.scalar(select(func.now()))
        await scheduler.recover_pending_dispatches()
        retry.assert_awaited_once_with("process_agent_run", run.id, _job_id=job_id)
        async with sessions() as db:
            record = await db.get(AgentRunDispatch, run.id)
            assert (record.attempt, record.last_error_type) == (attempt, None)
            assert record.next_check_at > await db.scalar(select(func.now()))
            assert not await AgentRunRepository(db).list_run_attempts(run.id)
        assert await redis.zrange(queue_name, 0, -1) == [job_id.encode()]
    finally:
        keys = [key async for key in redis.scan_iter(match=f"*{run.id}*")]
        if keys:
            await redis.delete(*keys)


@pytest.mark.parametrize("timed_out", [True, False])
async def test_slow_check_cannot_overwrite_newer_dispatch(sessions, isolated_queue, pending_delivery, monkeypatch, timed_out):
    """新进程确认仍在排队后，旧检查既不能记错，也不能判定补发耗尽。"""
    monkeypatch.setattr(scheduler, "RUN_DISPATCH_MAX_RETRIES", 0)
    run, job = pending_delivery
    redis, _, queue_name, _ = isolated_queue
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(_):
        entered.set()
        await release.wait()
        if timed_out:
            raise ConnectionError("old check timed out")
        return JobStatus.not_found

    await scheduler.recover_pending_dispatches()
    await _expire_dispatch(sessions, run.id)
    with monkeypatch.context() as patch:
        patch.setattr(Job, "status", blocked)
        stale = asyncio.create_task(deliver(run.id))
        await asyncio.wait_for(entered.wait(), 5)
    try:
        async with asyncio.timeout(5):
            await _expire_dispatch(sessions, run.id)
            await scheduler.recover_pending_dispatches()
    finally:
        release.set()
        assert await stale is not timed_out
    async with sessions() as db:
        assert (await db.get(AgentRun, run.id)).status == "pending"
        record = await db.get(AgentRunDispatch, run.id)
        assert (record.attempt, record.last_error_type) == (1, None)
        assert record.next_check_at > await db.scalar(select(func.now()))
    assert await redis.zrange(queue_name, 0, -1) == [job.job_id.encode()]
    assert await job.status() == JobStatus.queued


@pytest.mark.parametrize("loss", ["before_claim", "after_claim", "cancel_after_retry"])
async def test_run_after_arq_process_exit(sessions, isolated_queue, pending_delivery, loss):
    """未领的原 Run 可恢复，已领后失联或用户取消的 Run 不再执行。"""
    run, job = pending_delivery
    redis, _, queue_name, _ = isolated_queue
    async with sessions() as db:
        schema = await db.scalar(text("SELECT current_schema()")) if loss == "after_claim" else None
    process = multiprocessing.get_context("spawn").Process(target=_exit_during_delivery, args=(queue_name, schema))
    process.start()
    try:
        await asyncio.to_thread(process.join, 30)
        assert process.exitcode == 17
    finally:
        if process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join)
    assert await job.status() == JobStatus.in_progress
    async with sessions() as db:
        current = await db.get(AgentRun, run.id)
        assert (current.status, current.worker_id) == (("running", "lost") if schema else ("pending", None))
    await asyncio.gather(scheduler.recover_pending_dispatches(), scheduler.recover_pending_dispatches())
    assert await redis.zcard(queue_name) == 1
    if schema:
        expired = current.lease_expires_at + timedelta(seconds=1)
        assert await leases.reconcile_expired_run_leases(now=expired) == [run.id]
    else:
        await asyncio.sleep(1.05)
    if loss == "before_claim":
        async with sessions() as db:
            recovery_schema = await db.scalar(text("SELECT current_schema()"))
        spawn = multiprocessing.get_context("spawn")
        barrier = spawn.Barrier(2)
        scanner = spawn.Process(target=_recover_in_another_process, args=(queue_name, recovery_schema, barrier))
        scanner.start()
        try:
            await _recover_together(redis, barrier)
            await asyncio.to_thread(scanner.join, 30)
            assert scanner.exitcode == 0
        finally:
            if scanner.is_alive():
                scanner.kill()
                await asyncio.to_thread(scanner.join)
    else:
        await asyncio.gather(scheduler.recover_pending_dispatches(), scheduler.recover_pending_dispatches())
    assert await redis.zcard(queue_name) == (1 if schema else 2)
    if loss == "cancel_after_retry":
        async with sessions() as db:
            await turns.cancel_turn(db=db, scope=SCOPE, thread_id=run.thread_id, turn_id=run.turn_id, idempotency_key="cancel")

    async def claim(ctx, run_id):
        await leases.mark_run_running(run_id, f"replacement:{ctx['job_id']}")

    worker = await _start_deliveries(isolated_queue, claim)
    await asyncio.wait_for(asyncio.gather(*worker.tasks.values()), 5)
    await scheduler.recover_pending_dispatches()
    async with sessions() as db:
        current = (await db.scalars(select(AgentRun))).one()
        attempts = list(await db.execute(select(AgentRunAttempt.worker_id, AgentRunAttempt.outcome)))
        assert current.id == run.id
        if loss == "before_claim":
            assert current.status == "running" and current.worker_id.startswith("replacement:")
            assert attempts == [(current.worker_id, None)]
        elif loss == "after_claim":
            assert (current.status, current.error_type, current.worker_id) == ("failed", "worker_lease_expired", None)
            assert attempts == [("lost", "lease_expired")]
        else:
            assert current.status == "cancelled" and current.worker_id is None and not attempts
        assert (await db.get(AgentTurn, run.turn_id)).status == current.status
        assert (await db.execute(select(Message.id, Message.content, Message.run_id))).all() == [
            (run.input_message_id, "message-0", run.id)
        ]
    assert await job.status() == JobStatus.in_progress
    assert await redis.zrange(queue_name, 0, -1) == [job.job_id.encode()]


@pytest.mark.parametrize("loss", ["full_page", "missing_queue_entry", "retained_result"])
async def test_recovery_reaches_pending_run(sessions, isolated_queue, pending_delivery, loss):
    """旧任务占满读取页或丢失队列项，补投都要让原 Run 取得唯一执行者。"""
    run, job = pending_delivery
    redis, namespace, queue_name, workers = isolated_queue

    async def claim(ctx, run_id):
        await leases.mark_run_running(run_id, "replacement")

    worker = YuxiWorker(
        functions=[arq_func(claim, name="process_agent_run", keep_result=0)],
        redis_pool=redis,
        queue_name=queue_name,
        health_check_key=f"arq:{namespace}:health",
        handle_signals=False,
        max_jobs=140,
    )
    workers.append(worker)
    if loss == "full_page":
        blocked = [f"run:{namespace}-{i}" for i in range(worker.queue_read_limit - 1)]
        async with redis.pipeline() as pipe:
            pipe.zadd(queue_name, dict.fromkeys(blocked, 1))
            for job_id in [*blocked, job.job_id]:
                pipe.set(in_progress_key_prefix + job_id, "1", ex=86440)
            await pipe.execute()
        assert await job.status() == JobStatus.in_progress
    elif loss == "missing_queue_entry":
        await redis.zrem(queue_name, job.job_id)
        assert await job.info() is not None and await job.status() == JobStatus.not_found
    else:

        async def end_before_claim(ctx, run_id):
            return "not claimed"

        await _start_deliveries(isolated_queue, end_before_claim, keep_result=300)
        assert await job.result(timeout=3, poll_delay=0.01) == "not claimed"
        assert await job.status() == JobStatus.complete

    original = await redis.zrange(queue_name, 0, -1)
    await scheduler.recover_pending_dispatches()
    assert await redis.zrange(queue_name, 0, -1) == original
    await asyncio.sleep(1.05)
    await asyncio.gather(scheduler.recover_pending_dispatches(), scheduler.recover_pending_dispatches())
    assert await redis.zrange(queue_name, 0, -1) == [*original, f"{job.job_id}:1".encode()]

    for _ in range(2):
        await worker._poll_iteration()
        await asyncio.wait_for(asyncio.gather(*worker.tasks.values()), 5)
    async with sessions() as db:
        current = (await db.scalars(select(AgentRun))).one()
        assert (current.id, current.status, current.worker_id) == (run.id, "running", "replacement")
        assert list(await db.scalars(select(AgentRunAttempt.worker_id))) == ["replacement"]
        assert list(await db.scalars(select(Message.id))) == [run.input_message_id]
    assert await redis.zrange(queue_name, 0, -1) == original
    if loss == "full_page":
        assert await job.status() == JobStatus.in_progress


async def test_delayed_arq_retry_keeps_original_job(isolated_queue, pending_delivery):
    """ARQ 已安排重试时，恢复扫描不能另发一份可立即执行的任务。"""
    _, job = pending_delivery
    redis, _, queue_name, _ = isolated_queue

    async def defer(ctx, run_id):
        raise Retry(defer=300)

    worker = await _start_deliveries(isolated_queue, defer)
    await asyncio.wait_for(worker.tasks[job.job_id], 5)
    assert await job.status() == JobStatus.deferred
    await scheduler.recover_pending_dispatches()
    await asyncio.sleep(1.05)
    await scheduler.recover_pending_dispatches()
    assert await redis.zrange(queue_name, 0, -1) == [job.job_id.encode()]
    assert await job.status() == JobStatus.deferred


async def _expire_dispatch(sessions, run_id):
    """推进数据库检查时间，保留 ARQ 任务和执行标志。"""
    async with sessions.begin() as db:
        record = await db.get(AgentRunDispatch, run_id)
        if record is not None:
            record.next_check_at = await db.scalar(select(func.now()))


async def test_repeated_stalls_fail_once_and_pause_remaining_input(sessions, isolated_queue, pending_delivery):
    """四次通知都卡在领取前，结束当前轮并保留后续待办。迟到的执行者不能再领取。"""
    run, _ = pending_delivery
    redis, _, queue_name, workers = isolated_queue
    queued = await send_input(sessions, "QUEUED", mode="follow_up")
    release = asyncio.Event()

    async def stalled(ctx, run_id):
        await release.wait()
        assert not await leases.mark_run_running(run_id, f"owner:{ctx['job_id']}")

    for expected in range(1, 5):
        await _expire_dispatch(sessions, run.id)
        await scheduler.recover_pending_dispatches()
        assert await redis.zcard(queue_name) == expected
        # 即使最后一次通知已发出，仍在排队的任务也不应超限。
        await _expire_dispatch(sessions, run.id)
        await scheduler.recover_pending_dispatches()
        assert await redis.zcard(queue_name) == expected
        await _start_deliveries(isolated_queue, stalled)

    await _expire_dispatch(sessions, run.id)
    await scheduler.recover_pending_dispatches()
    await scheduler.recover_pending_dispatches()
    release.set()
    await asyncio.wait_for(asyncio.gather(*(task for worker in workers for task in worker.tasks.values())), 5)
    async with sessions() as db:
        current = await db.get(AgentRun, run.id)
        assert (current.status, current.error_type) == ("failed", "dispatch_exhausted")
        assert (await db.get(AgentTurn, run.turn_id)).status == "failed"
        assert (await db.get(Message, run.input_message_id)).delivery_status == "failed"
        assert (await db.scalar(select(Session).where(Session.thread_id == run.thread_id))).queue_paused
        assert (await db.get(AgentInput, queued["input_id"])).status == "pending"
        assert not await AgentRunRepository(db).list_run_attempts(run.id)
        assert list(await db.scalars(select(Message.id))) == [run.input_message_id]
    assert await redis.zcard(queue_name) == 0


async def test_failed_queue_check_must_recheck_before_resending(sessions, pending_delivery, isolated_queue, monkeypatch):
    """末次复查遇到网络故障，恢复后仍须识别排队中的旧通知。"""
    run, job = pending_delivery
    redis, _, queue_name, _ = isolated_queue
    async with sessions.begin() as db:
        db.add(AgentRunDispatch(run_id=run.id, attempt=4, next_check_at=func.now()))
    with monkeypatch.context() as outage:
        outage.setattr(Job, "status", AsyncMock(side_effect=TimeoutError()))
        assert not await scheduler.deliver(run.id)
    await _expire_dispatch(sessions, run.id)
    assert await scheduler.deliver(run.id)
    assert await redis.zrange(queue_name, 0, -1) == [job.job_id.encode()]


async def test_old_notification_back_in_queue_prevents_failure(sessions, pending_delivery):
    """ARQ 将先前的通知放回队列后，即使末次通知已丢，原任务也应保留。"""
    run, job = pending_delivery
    async with sessions.begin() as db:
        db.add(AgentRunDispatch(run_id=run.id, attempt=4, next_check_at=func.now()))
    assert await scheduler.deliver(run.id)
    assert await job.status() == JobStatus.queued
    async with sessions() as db:
        assert (await db.get(AgentRun, run.id)).status == "pending"


async def test_capacity_wait_is_not_a_lost_delivery(sessions, isolated_queue, pending_delivery, monkeypatch):
    """执行名额不足时 worker 已收到任务，不消耗补发机会。"""
    run, _ = pending_delivery
    available = False

    async def claim(ctx, run_id):
        assert await leases.mark_run_running(run_id, "owner") is available

    slot = AsyncMock(return_value=False)
    monkeypatch.setattr(scheduler.CooperationRepository, "claim_execution_slot", slot)
    for index in range(6):
        available = slot.return_value = index == 5
        await _expire_dispatch(sessions, run.id)
        await scheduler.recover_pending_dispatches()
        worker = await _start_deliveries(isolated_queue, claim)
        await asyncio.wait_for(asyncio.gather(*worker.tasks.values()), 5)
    async with sessions() as db:
        assert (await db.get(AgentRun, run.id)).status == "running"
        assert list(await db.scalars(select(AgentRunAttempt.worker_id))) == ["owner"]


@pytest.fixture
def publication(sessions, monkeypatch):
    """仅在提交后的发布点制造故障，回读证明 Run 已独立可见。"""
    state = SimpleNamespace(failed=True, attempts=[])

    async def enqueue(run_id, *, attempt):
        """每次发布都必须绑定已提交的 pending Run 与当前 Turn。"""
        async with sessions() as db:
            run = await db.get(AgentRun, run_id)
            turn = await db.get(AgentTurn, run.turn_id)
            assert run.status == "pending" and turn.current_run_id == run_id
        assert attempt == 1
        state.attempts.append(run_id)
        if state.failed:
            raise ConnectionError("queue unavailable")

    monkeypatch.setattr(scheduler, "deliver", deliver)
    monkeypatch.setattr(threads, "deliver", deliver)
    monkeypatch.setattr("yuxi.modules.agents.services.transport.enqueue_agent_run", enqueue)
    return state


async def test_http_input_publication_failure_keeps_receipt_and_exact_run(sessions, publication):
    """普通 HTTP 输入得到稳定回执；恢复复用同一 Input、Turn、Run。"""
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(router, prefix="/api/v1/agents")

    async def database():
        """请求结束前由真实接收用例提交数据库事实。"""
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[require_public_context] = lambda: SimpleNamespace(scope=SCOPE)
    payload = {
        "events": [
            {"type": "agent.session.input.message", "input": [{"role": "user", "content": [{"type": "input_text", "text": "WORK"}]}]}
        ]
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/agents/sessions/input-thread/events", headers={"Idempotency-Key": "http-work"}, json=payload)
        assert response.status_code == 202, response.text
        accepted = response.json()
        replay = await client.post("/api/v1/agents/sessions/input-thread/events", headers={"Idempotency-Key": "http-work"}, json=payload)
        assert replay.status_code == 202 and replay.json() == accepted

    async with sessions() as db:
        item = await db.get(AgentInput, accepted["input_id"])
        receipt = await db.get(AgentInputReceipt, accepted["event_id"])
        turn_id, run_id = item.turn_id, item.consumed_run_id
        assert item.status == "consumed" and turn_id and run_id
        assert receipt.input_id == item.id and receipt.run_id is None and receipt.turn_id is None
        assert (await db.get(AgentTurn, turn_id)).current_run_id == run_id
        assert (await db.get(AgentRun, run_id)).status == "pending"

    publication.failed = False
    await scheduler.recover_pending_dispatches()
    async with sessions() as db:
        item = await db.get(AgentInput, accepted["input_id"])
        assert (item.turn_id, item.consumed_run_id) == (turn_id, run_id)
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 1
        assert await db.scalar(select(func.count()).select_from(AgentInputReceipt)) == 1
        assert await db.scalar(select(func.count()).select_from(AgentTurn)) == 1
        assert await db.scalar(select(func.count()).select_from(AgentRun)) == 1
    assert publication.attempts == [run_id, run_id]


async def test_continue_queue_publication_failure_keeps_committed_control_receipt(sessions, publication):
    """继续命令发布失败后仍可重放，暂停解除和执行归属不会重建。"""
    queued = await send_input(sessions, "QUEUED", mode="follow_up")
    async with sessions() as db:
        accepted = await threads.continue_queue(db=db, scope=SCOPE, thread_id="input-thread", idempotency_key="continue")
        replay = await threads.continue_queue(db=db, scope=SCOPE, thread_id="input-thread", idempotency_key="continue")
        assert accepted == replay and accepted["run_id"] and accepted["turn_id"]
    async with sessions() as db:
        item = await db.get(AgentInput, queued["input_id"])
        receipt = await db.get(AgentInputReceipt, accepted["event_id"])
        assert (item.turn_id, item.consumed_run_id) == (accepted["turn_id"], accepted["run_id"])
        assert (receipt.turn_id, receipt.run_id) == (item.turn_id, item.consumed_run_id)
        thread = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        assert thread.queue_paused is False
        assert await db.scalar(select(func.count()).select_from(AgentRun)) == 1
    assert publication.attempts == [accepted["run_id"]]


async def test_recovery_rejects_failed_publication_for_ready_input_and_pending_run(sessions, publication):
    """首次领取和后续补投失败均在当轮阻止恢复健康，并保留同一 Run。"""
    queued = await send_input(sessions, "QUEUED", mode="follow_up")
    async with sessions() as db:
        thread = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        thread.queue_paused = False
        await db.commit()

    with pytest.raises(RuntimeError, match="待执行任务补投失败：1 条"):
        await scheduler.recover_pending_dispatches()
    async with sessions() as db:
        item = await db.get(AgentInput, queued["input_id"])
        turn_id, run_id = item.turn_id, item.consumed_run_id
        assert item.status == "consumed" and turn_id and run_id
        assert (await db.get(AgentRun, run_id)).status == "pending"

    with pytest.raises(RuntimeError, match="待执行任务补投失败：1 条"):
        await scheduler.recover_pending_dispatches()
    publication.failed = False
    await scheduler.recover_pending_dispatches()
    async with sessions() as db:
        item = await db.get(AgentInput, queued["input_id"])
        assert (item.turn_id, item.consumed_run_id) == (turn_id, run_id)
        assert (await db.get(AgentTurn, turn_id)).current_run_id == run_id
        assert await db.scalar(select(func.count()).select_from(AgentRun)) == 1
    assert publication.attempts == [run_id, run_id, run_id]
