"""用独立 Redis 队列证明本地过滤保留竞争、完成和重试，不调用模型。"""

import asyncio
import uuid

import pytest
import pytest_asyncio
from arq import create_pool
from arq.constants import in_progress_key_prefix
from arq.worker import Retry, Worker

from yuxi.infrastructure.redis import get_arq_redis_settings
from yuxi.workers.arq import YuxiWorker

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def record_result(ctx, label):
    """慢任务等待显式释放，完成事实写入本测试独占的 Redis 列表。"""
    if label == "slow":
        ctx["started"].set()
        await ctx["release"].wait()
    await ctx["redis"].rpush(ctx["results_key"], label)
    return label


async def retry_once(ctx):
    """首轮主动重试或等待取消，第二轮返回实际 attempt 编号。"""
    attempt = ctx["job_try"]
    await ctx["redis"].rpush(ctx["results_key"], f"attempt-{attempt}")
    if attempt == 1:
        if ctx["cancel_first"]:
            ctx["started"].set()
            await ctx["release"].wait()
        else:
            raise Retry(defer=0)
    return attempt


@pytest_asyncio.fixture
async def isolated_queue():
    """只清理随机命名空间内本测试创建的队列、任务与结果。"""
    redis = await create_pool(get_arq_redis_settings())
    namespace = f"pytest-worker-{uuid.uuid4().hex}"
    queue_name = f"arq:{namespace}:queue"
    workers = []
    try:
        yield redis, namespace, queue_name, workers
    finally:
        tasks = [task for worker in workers for task in worker.tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)
        keys = [key async for key in redis.scan_iter(match=f"*{namespace}*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


def make_worker(state, worker_class=YuxiWorker, *, cancel_first=False):
    """使用真实 ARQ 执行器，运行时控制与键空间局限于本测试。"""
    redis, namespace, queue_name, workers = state
    worker = worker_class(
        functions=[record_result, retry_once],
        redis_pool=redis,
        queue_name=queue_name,
        health_check_key=f"arq:{namespace}:health",
        handle_signals=False,
        max_jobs=20,
        ctx={
            "redis": redis,
            "results_key": f"arq:{namespace}:results",
            "started": asyncio.Event(),
            "release": asyncio.Event(),
            "cancel_first": cancel_first,
        },
    )
    workers.append(worker)
    return worker


@pytest.mark.parametrize("worker_class", [Worker, YuxiWorker])
async def test_refill_avoids_redis_for_local_running_job(isolated_queue, monkeypatch, worker_class):
    """原实现触发精确旧任务 guard；优化实现可在旧任务未完成时完成新任务。"""
    redis, namespace, queue_name, _ = isolated_queue
    worker = make_worker(isolated_queue, worker_class)
    old_id, new_id = f"{namespace}-old", f"{namespace}-new"
    old_job = await redis.enqueue_job("record_result", "slow", _queue_name=queue_name, _job_id=old_id)
    await asyncio.wait_for(worker._poll_iteration(), timeout=3)
    await asyncio.wait_for(worker.ctx["started"].wait(), timeout=3)
    new_job = await redis.enqueue_job("record_result", "fast", _queue_name=queue_name, _job_id=new_id)
    original_pipeline = redis.pipeline

    def guarded_pipeline(*args, **kwargs):
        """只拦截已经由本进程执行的精确任务，其他 Redis 操作仍真实执行。"""
        pipeline = original_pipeline(*args, **kwargs)
        original_watch = pipeline.watch

        async def watch(*names):
            """重复旧任务检查必须在正确原因上失败。"""
            assert in_progress_key_prefix + old_id not in names, "重复检查本地运行任务"
            return await original_watch(*names)

        pipeline.watch = watch
        return pipeline

    monkeypatch.setattr(redis, "pipeline", guarded_pipeline)
    if worker_class is Worker:
        with pytest.raises(AssertionError, match="重复检查本地运行任务"):
            await asyncio.wait_for(worker._poll_iteration(), timeout=3)
        return

    await asyncio.wait_for(worker._poll_iteration(), timeout=3)
    assert await new_job.result(timeout=3, poll_delay=0.01) == "fast"
    assert not worker.tasks[old_id].done()
    assert await redis.lrange(worker.ctx["results_key"], 0, -1) == [b"fast"]
    worker.ctx["release"].set()
    assert await old_job.result(timeout=3, poll_delay=0.01) == "slow"
    assert await redis.lrange(worker.ctx["results_key"], 0, -1) == [b"fast", b"slow"]


async def test_two_workers_still_have_one_winner(isolated_queue):
    """跨 Worker 同时看到候选时，真实 Redis 竞争仍只执行一次。"""
    redis, namespace, queue_name, _ = isolated_queue
    workers = [make_worker(isolated_queue), make_worker(isolated_queue)]
    job_id = f"{namespace}-race"
    job = await redis.enqueue_job("record_result", "slow", _queue_name=queue_name, _job_id=job_id)
    await asyncio.wait_for(asyncio.gather(*(worker.start_jobs([job_id.encode()]) for worker in workers)), timeout=3)
    winners = [worker for worker in workers if job_id in worker.tasks]
    assert len(winners) == 1
    winner = winners[0]
    await asyncio.wait_for(winner.ctx["started"].wait(), timeout=3)
    assert await redis.lrange(winner.ctx["results_key"], 0, -1) == []
    winner.ctx["release"].set()
    assert await job.result(timeout=3, poll_delay=0.01) == "slow"
    assert await redis.lrange(winner.ctx["results_key"], 0, -1) == [b"slow"]


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_finished_task_can_be_retried_before_poll_cleanup(isolated_queue, cancel_first):
    """已结束的本地 Task 即使仍在 tasks 字典中，也不能挡住 Retry 或取消后的重试。"""
    redis, namespace, queue_name, _ = isolated_queue
    worker = make_worker(isolated_queue, cancel_first=cancel_first)
    job_id = f"{namespace}-retry"
    job = await redis.enqueue_job("retry_once", _queue_name=queue_name, _job_id=job_id)
    await asyncio.wait_for(worker.start_jobs([job_id.encode()]), timeout=3)
    if cancel_first:
        await asyncio.wait_for(worker.ctx["started"].wait(), timeout=3)
        worker.tasks[job_id].cancel()
    await asyncio.wait_for(worker.tasks[job_id], timeout=3)
    assert worker.tasks[job_id].done()
    assert await redis.zscore(queue_name, job_id) is not None
    await asyncio.wait_for(worker.start_jobs([job_id.encode()]), timeout=3)
    assert await job.result(timeout=3, poll_delay=0.01) == 2
    assert await redis.lrange(worker.ctx["results_key"], 0, -1) == [b"attempt-1", b"attempt-2"]


async def test_sandbox_queue_only_accepts_signed_command_ids(isolated_queue, monkeypatch):
    """真实队列只收签名编号，重复投递去重，先于等待提交的通知能立即读取。"""
    from cryptography.fernet import Fernet

    from yuxi.modules.agents.services import transport

    redis, _, queue_name, _ = isolated_queue
    command_id = uuid.uuid4().hex
    credential_key = Fernet.generate_key().decode()
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", credential_key)
    monkeypatch.setenv("SANDBOX_QUEUE_SIGNING_KEY", "test-queue-signing-key-at-least-32-bytes")
    monkeypatch.setattr(transport, "SANDBOX_QUEUE", queue_name)

    async def pool():
        """复用隔离测试的 Redis 连接。"""
        return redis

    monkeypatch.setattr(transport, "get_arq_pool", pool)
    monkeypatch.setattr(transport, "get_redis_client", pool)
    job_id = f"sandbox:{command_id}"
    key = f"arq:job:{job_id}"
    try:
        await transport.enqueue_sandbox_command(command_id)
        await transport.enqueue_sandbox_command(command_id)
        assert await redis.zrange(queue_name, 0, -1) == [job_id.encode()]
        raw = await redis.get(key)
        assert transport.deserialize_sandbox_job(raw)["a"] == [command_id]
        with monkeypatch.context() as runner_env:
            runner_env.setenv("SANDBOX_QUEUE_SIGNING_KEY", credential_key)
            with pytest.raises(ValueError, match="沙盒任务签名无效"):
                transport.deserialize_sandbox_job(raw)
            runner_env.delenv("SANDBOX_QUEUE_SIGNING_KEY")
            with pytest.raises(ValueError, match="SANDBOX_QUEUE_SIGNING_KEY"):
                transport.deserialize_sandbox_job(raw)
        with pytest.raises(ValueError, match="签名"):
            transport.deserialize_sandbox_job(raw.replace(command_id.encode(), uuid.uuid4().hex.encode()))
        await transport.publish_sandbox_event(command_id)
        cursor = await transport.wait_sandbox_event(command_id, "0-0", 1)
        assert cursor != "0-0"
        await transport.publish_sandbox_event(command_id)
        assert await transport.wait_sandbox_event(command_id, cursor, 1) != cursor
    finally:
        await redis.delete(key, f"sandbox:events:{command_id}")


async def test_sandbox_readiness_requires_control_and_arq(isolated_queue, monkeypatch):
    """Redis 轮询仍在运行时，失去数据库控制能力也不能续健康。"""
    import time
    from types import SimpleNamespace

    from yuxi.infrastructure import worker_health
    from yuxi.sandbox_runner.consumer import SandboxWorker

    redis, _, _, _ = isolated_queue
    worker = make_worker(isolated_queue, SandboxWorker)
    worker.health_check_interval = worker_health.SANDBOX_HEALTH_INTERVAL_SECONDS

    async def client():
        """使用本次测试的隔离 Redis 连接。"""
        return redis

    monkeypatch.setattr(worker_health, "SANDBOX_HEALTH_KEY", worker.health_check_key)
    monkeypatch.setattr(worker_health, "get_async_redis_client", client)
    worker.control_at = time.monotonic() - 30
    await worker.record_health()
    with pytest.raises(RuntimeError, match="未就绪"):
        await worker_health.require_sandbox_consumer()

    def unavailable():
        """控制面失联时不能靠 Redis 可读继续接流量。"""
        raise RuntimeError("backend unavailable")

    worker.control_at = time.monotonic()
    worker.ctx["runner"] = SimpleNamespace(backend=SimpleNamespace(health=unavailable))
    with pytest.raises(RuntimeError, match="backend unavailable"):
        await worker.record_health()
    with pytest.raises(RuntimeError, match="未就绪"):
        await worker_health.require_sandbox_consumer()
    worker.ctx["runner"].backend.health = lambda: {"ok": True}
    await worker.record_health()
    await worker_health.require_sandbox_consumer()


async def test_sandbox_redis_disconnect_during_reservation_releases_slot(isolated_queue, monkeypatch):
    """仅有的执行槽在 WATCH 遇到断线后仍能实际执行原任务。"""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from yuxi.sandbox_runner.consumer import SandboxWorker

    redis, _, queue_name, _ = isolated_queue
    worker = make_worker(isolated_queue, SandboxWorker)
    worker.max_jobs = 1
    previous = "sandbox:" + uuid.uuid4().hex
    old = await redis.enqueue_job("record_result", "old", _queue_name=queue_name, _job_id=previous, _expires=20)
    await worker._poll_iteration()
    assert await old.result(timeout=3, poll_delay=0.01) == "old"
    assert worker.tasks[previous].done()
    await redis.delete(f"arq:result:{previous}")
    job_id = "sandbox:" + uuid.uuid4().hex
    job = await redis.enqueue_job("record_result", "fast", _queue_name=queue_name, _job_id=job_id, _expires=20)
    await redis.zadd(queue_name, {b"bad-utf8-\xff": 1})

    async def disconnected(*args):
        """在 ARQ 占用槽位之后、注册任务之前模拟断开。"""
        raise RedisConnectionError("disconnected")

    await redis.set(in_progress_key_prefix + job_id, b"1", ex=10)
    with monkeypatch.context() as patch:
        patch.setattr(type(redis.pipeline()), "__aexit__", disconnected)
        with pytest.raises(RedisConnectionError):
            await worker.start_jobs([job_id.encode()])
    assert worker.job_counter == 0
    await redis.delete(in_progress_key_prefix + job_id)
    with monkeypatch.context() as patch:
        patch.setattr(type(redis.pipeline()), "watch", disconnected)
        with pytest.raises(RedisConnectionError):
            await worker._poll_iteration()
    await worker._poll_iteration()
    assert await job.result(timeout=3, poll_delay=0.01) == "fast"
    assert await redis.zcard(queue_name) == 0
    await redis.delete(f"arq:result:{job_id}")
    assert await redis.lrange(worker.ctx["results_key"], 0, -1) == [b"old", b"fast"]
