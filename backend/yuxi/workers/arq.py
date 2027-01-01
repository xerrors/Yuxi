"""ARQ 负责读队列和领取任务，Yuxi 跳过已在执行的候选。"""

import asyncio
from itertools import batched

from arq.jobs import Job, JobStatus
from arq.worker import Worker, get_kwargs


class YuxiWorker(Worker):
    """过滤本地和其他进程的在途任务，保留 ARQ 的领取竞争和重试。"""

    async def start_jobs(self, job_ids: list[bytes]) -> None:
        """普通队列直接领取。有积压时跳过其他进程已领取的任务。"""
        candidates = []
        for job_id in job_ids:
            task = self.tasks.get(job_id.decode())
            if task is None or task.done():
                candidates.append(job_id)
        full = bool(job_ids) and (len(job_ids) == self.queue_read_limit or self.burst)
        if full or len(candidates) > self.max_jobs:
            candidates = await self._ready_jobs(candidates)
        await super().start_jobs(candidates)
        self._advance_page(len(job_ids) if full and not candidates else 0)

    async def _ready_jobs(self, job_ids: list[bytes]) -> list[bytes]:
        """按队列顺序查 ARQ 状态，候选足够填满空位就停止。"""
        # 最多借用半个连接池，给执行中的任务和健康上报留出连接。
        batch_size = max(1, min(8, self.pool.connection_pool.max_connections // 2))
        ready = []
        for page in batched(job_ids, batch_size):
            states = await asyncio.gather(*(Job(item.decode(), self.pool, _queue_name=self.queue_name).status() for item in page))
            ready.extend(item for item, state in zip(page, states, strict=True) if state == JobStatus.queued)
            if len(ready) >= self.max_jobs - self.job_counter:
                break
        return ready

    def _advance_page(self, blocked: int) -> None:
        """ARQ 0.28 只提供内部读取偏移量。全页被占用就续读，否则回到队首。"""
        self._queue_read_offset = self._queue_read_offset + blocked if blocked else 0


def run_worker(settings: type) -> None:
    """让正式入口和诊断入口复用同一 Worker 与既有生命周期。"""
    YuxiWorker(**get_kwargs(settings)).run()
