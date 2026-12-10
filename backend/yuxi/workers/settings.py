"""ARQ worker 的任务注册、并发配置与生命周期回调。"""

from __future__ import annotations

from arq import cron
from arq.worker import func

from yuxi.bootstrap.capabilities import knowledge_enabled
from yuxi.bootstrap.worker import shutdown, startup
from yuxi.infrastructure.redis import get_arq_redis_settings
from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.infrastructure.worker_health import WORKER_HEALTH_INTERVAL_SECONDS, WORKER_HEALTH_KEY
from yuxi.modules.agents.services.runner import RUN_TIMEOUT_SECONDS, process_agent_run
from yuxi.modules.background_jobs.dispatch import BACKGROUND_JOB_DEFAULT_TIMEOUT_SECONDS
from yuxi.modules.extensions.mcp.oauth_service import cleanup_expired_mcp_oauth_attempts
from yuxi.workers.background_jobs import process_background_job


def worker_max_jobs() -> int:
    """读取单个 ARQ worker 的并发任务上限。"""
    return get_int_env("ARQ_MAX_JOBS", 10)


class WorkerSettings:
    """为 ARQ 提供 Yuxi 任务、并发和生命周期配置。"""

    functions = [
        func(process_agent_run, timeout=RUN_TIMEOUT_SECONDS + 30, keep_result=0),
        func(process_background_job, timeout=BACKGROUND_JOB_DEFAULT_TIMEOUT_SECONDS + 30),
    ]
    cron_jobs = [
        cron(cleanup_expired_mcp_oauth_attempts, second=0, run_at_startup=True),
    ]
    if knowledge_enabled():
        from yuxi.modules.knowledge.services.projection_cleanup import process_knowledge_projections

        cron_jobs.append(cron(process_knowledge_projections, second={15, 45}, run_at_startup=True))
    max_jobs = worker_max_jobs()
    # 交互请求避免继承 ARQ 默认的 500ms 空闲轮询等待。
    poll_delay = 0.05
    # ARQ 的传输重投仍适用于 pending Run 和共用 Worker 的后台作业。
    max_tries = 2
    retry_jobs = True
    # Agent 的业务时限由 runner 拥有，ARQ 额外保留清理与终态提交时间。
    job_timeout = RUN_TIMEOUT_SECONDS + 30
    keep_result = 60
    health_check_interval = WORKER_HEALTH_INTERVAL_SECONDS
    health_check_key = WORKER_HEALTH_KEY
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = get_arq_redis_settings()
