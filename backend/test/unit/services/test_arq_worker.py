"""验证本地候选过滤不隐藏已结束任务，也不改变其他候选的顺序。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arq.jobs import Job, JobStatus
from arq.worker import Worker

from yuxi.workers.arq import YuxiWorker


@pytest.mark.asyncio
async def test_only_running_tasks_are_filtered(monkeypatch):
    """跳过本地和远端执行中的任务，已结束或取消的任务仍可参与领取。"""
    loop = asyncio.get_running_loop()
    live, done, cancelled = [loop.create_future() for _ in range(3)]
    done.set_result(None)
    cancelled.cancel()

    async def status(job):
        assert job.job_id != "live"
        return {"busy": JobStatus.in_progress, "later": JobStatus.deferred}.get(job.job_id, JobStatus.queued)

    monkeypatch.setattr(Job, "status", status)
    pool = SimpleNamespace(connection_pool=SimpleNamespace(max_connections=16))
    worker = YuxiWorker(functions=[asyncio.sleep], redis_pool=pool, handle_signals=False, queue_read_limit=7)
    worker.tasks = {"live": live, "done": done, "cancelled": cancelled}
    parent = AsyncMock()
    monkeypatch.setattr(Worker, "start_jobs", parent)
    try:
        await worker.start_jobs([b"live", b"remote", b"busy", b"done", b"later", b"cancelled", b"new"])
        assert parent.call_args.args[0] == [b"remote", b"done", b"cancelled", b"new"]
    finally:
        live.cancel()
