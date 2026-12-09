"""独立命令队列和控制循环，ARQ 槽位只用于执行。"""

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager

from redis.exceptions import RedisError

from yuxi.infrastructure.redis import close_async_redis_client, get_arq_redis_settings
from yuxi.infrastructure.worker_health import SANDBOX_HEALTH_INTERVAL_SECONDS, SANDBOX_HEALTH_KEY
from yuxi.modules.agents.services.transport import SANDBOX_QUEUE, deserialize_sandbox_job
from yuxi.workers.arq import YuxiWorker

logger = logging.getLogger(__name__)


@asynccontextmanager
async def sandbox_consumer(runner, max_jobs: int):
    """先核对原环境，再接收新命令，关闭时先停止领取。"""
    await runner.maintain()
    worker = SandboxWorker(
        functions=[process_sandbox_command],
        ctx={"runner": runner},
        queue_name=SANDBOX_QUEUE,
        redis_settings=get_arq_redis_settings(),
        job_deserializer=deserialize_sandbox_job,
        max_jobs=max_jobs,
        job_timeout=3900,
        keep_result=0,
        retry_jobs=False,
        handle_signals=False,
        health_check_key=SANDBOX_HEALTH_KEY,
        health_check_interval=SANDBOX_HEALTH_INTERVAL_SECONDS,
        poll_delay=0.1,
        log_results=False,
    )
    # 预留后、回调前断线也能在 30 秒内重投。进程内任务和 PostgreSQL 许可分别防重。
    worker.in_progress_timeout_s = 5
    worker.control_at = time.monotonic()
    tasks = [asyncio.create_task(operation) for operation in (_control(runner, worker), _consume(worker))]
    try:
        yield
    finally:
        runner.begin_shutdown()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.close()
        await close_async_redis_client()


class SandboxWorker(YuxiWorker):
    """只有轮询队列和数据库控制循环都正常时才续写消费心跳。"""

    control_at = 0.0

    async def start_jobs(self, job_ids: list[bytes]) -> None:
        """ARQ 在 WATCH 前占用一个执行槽，Redis 断线不会进入任务完成回调。"""
        # ARQ 在反序列化签名正文前就会用队列成员构造 Redis 键。
        invalid = [job_id for job_id in job_ids if not re.fullmatch(rb"sandbox:[0-9a-f]{32}", job_id)]
        if invalid:
            await self.pool.zrem(self.queue_name, *invalid)
            job_ids = [job_id for job_id in job_ids if job_id not in invalid]
        try:
            await super().start_jobs(job_ids)
        except RedisError:
            # 已跳过的任务在 UNWATCH 前就已归还槽位，清理失败时不能再次释放。
            running = sum(not task.done() for task in self.tasks.values())
            # ARQ 先领取新任务，稍后才移除已完成任务。让已排队的完成回调先扣减计数。
            await asyncio.sleep(0)
            if self.job_counter > running:
                self._release_sem_dec_counter_on_complete()
            raise

    async def record_health(self) -> None:
        """控制协程阻塞或失去数据库连接时让旧心跳自然到期。"""
        if time.time() - self._last_health_check < self.health_check_interval:
            return
        if time.monotonic() - self.control_at > SANDBOX_HEALTH_INTERVAL_SECONDS:
            return
        await asyncio.to_thread(self.ctx["runner"].backend.health)
        await super().record_health()


async def process_sandbox_command(ctx: dict, command_id: str) -> None:
    """队列只寻址已经在数据库获得授权的命令。"""
    if ctx["job_id"] != f"sandbox:{command_id}":
        raise ValueError("沙盒任务编号不符")
    await ctx["runner"].process(command_id)


async def _control(runner, worker: SandboxWorker) -> None:
    """独立续租、检查停止和恢复，数据库短暂中断后继续核实。"""
    while True:
        runner.wake.clear()
        try:
            await runner.maintain()
            worker.control_at = time.monotonic()
        except Exception:
            logger.exception("沙盒命令维护失败")
        try:
            await asyncio.wait_for(runner.wake.wait(), timeout=1)
        except TimeoutError:
            pass


async def _consume(worker: SandboxWorker) -> None:
    """Redis 重连时保留 ARQ 正在执行的任务，只有进程关闭才取消。"""
    try:
        while True:
            try:
                await worker.main()
            except Exception:
                logger.exception("沙盒命令消费中断")
                await asyncio.sleep(1)
    finally:
        await worker.close()
