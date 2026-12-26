"""Worker 进程装配与后台执行维护。"""

import asyncio
import inspect
import time
from functools import partial

from yuxi.bootstrap.capabilities import assistant_enabled, knowledge_enabled
from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.schema import require_current_schema
from yuxi.infrastructure.redis import get_async_redis_client
from yuxi.infrastructure.worker_health import (
    JOB_RECONCILIATION_HEALTH_KEY,
    JOB_RECONCILIATION_HEALTH_TTL_SECONDS,
    JOB_RECONCILIATION_SECONDS,
    RUN_RECONCILIATION_SECONDS,
    WORKER_RECONCILIATION_HEALTH_KEY,
    WORKER_RECONCILIATION_HEALTH_TTL_SECONDS,
    publish_worker_health,
)
from yuxi.modules.agents.services.cooperation import reconcile_stopped_trees, recover_cooperation_waits
from yuxi.modules.agents.services.leases import (
    WORKER_ID,
    reconcile_expired_run_leases,
    reconcile_pending_runtime_cleanups,
)
from yuxi.modules.agents.services.scheduler import recover_pending_dispatches
from yuxi.modules.assistant.services.channel_worker import supervise_channels
from yuxi.modules.assistant.services.github import scan_github_watches
from yuxi.modules.assistant.services.inbox import scan_inbox_events
from yuxi.modules.assistant.services.wakeups import scan_session_wakeups
from yuxi.modules.extensions.triggers.github_watch import GitHubWatchBatch
from yuxi.modules.identity.provider import require_provider_config
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.knowledge.mcp.auth import require_knowledge_delegation_config
from yuxi.modules.schedules.service import claim_and_dispatch_due_jobs, recover_scheduled_dispatches
from yuxi.modules.workspace.services.quota import get_workspace_quota_bytes, scan_workspace_usage
from yuxi.workers.background_jobs import reconcile_and_publish_jobs

_RECONCILIATION_TASK_KEY = "agent_run_reconciliation_task"
_JOB_RECONCILIATION_TASK_KEY = "background_job_reconciliation_task"
_RUN_CLEANUP_TASK_KEY = "run_cleanup_task"
_CHECKPOINT_SWEEP_TASK_KEY = "checkpoint_sweep_task"
_WORKSPACE_USAGE_TASK_KEY = "workspace_usage_task"

CHECKPOINT_SWEEP_INTERVAL_SECONDS = 24 * 3600
CHECKPOINT_SWEEP_SLOT_KEY = "yuxi:checkpoint-sweep:slot"
WORKSPACE_USAGE_SCAN_INTERVAL_SECONDS = 300
_WAKEUP_TASK_KEY = "session_wakeup_task"
_INBOX_TASK_KEY = "assistant_inbox_task"
_CHANNEL_TASK_KEY = "assistant_channels_task"
_GITHUB_WATCH_TASK_KEY = "assistant_github_watch_task"


async def startup(ctx: dict) -> None:
    """初始化 worker 依赖。"""

    if not isinstance(ctx, dict):
        raise TypeError("ARQ worker context 必须是字典")
    ctx["worker_id"] = WORKER_ID
    assistant = assistant_enabled()
    knowledge = knowledge_enabled()
    if knowledge:
        require_knowledge_delegation_config()
    AuthUtils.require_security_secrets()
    require_provider_config()
    get_workspace_quota_bytes()
    pg_manager.initialize()
    await require_current_schema(pg_manager)
    from yuxi.modules.system.options import system_options
    from yuxi.modules.system.services.options import invalidate_option_cache

    await invalidate_option_cache(system_options.key)
    if knowledge:
        from yuxi.infrastructure.neo4j import get_shared_neo4j_connection
        from yuxi.modules.knowledge.runtime import knowledge_base

        # ARQ 消费与 pending 补发必须晚于后端就绪，启动失败保留持久任务意图。
        await knowledge_base.initialize()
        await asyncio.to_thread(get_shared_neo4j_connection)

    await _reconcile_agent_runs_once()
    await reconcile_and_publish_jobs()
    await _publish_job_reconciliation_health()
    ctx[_RECONCILIATION_TASK_KEY] = asyncio.create_task(_reconcile_agent_run_leases_forever())
    ctx[_JOB_RECONCILIATION_TASK_KEY] = asyncio.create_task(_reconcile_background_jobs_forever())
    ctx[_RUN_CLEANUP_TASK_KEY] = asyncio.create_task(_reconcile_run_cleanups_forever())
    ctx[_CHECKPOINT_SWEEP_TASK_KEY] = asyncio.create_task(_sweep_checkpoint_garbage_forever())
    ctx[_WORKSPACE_USAGE_TASK_KEY] = asyncio.create_task(_scan_workspace_usage_forever())
    if assistant:
        ctx[_INBOX_TASK_KEY] = asyncio.create_task(_scan_assistant_forever("inbox", scan_inbox_events))
        ctx[_CHANNEL_TASK_KEY] = asyncio.create_task(supervise_channels())
        ctx[_WAKEUP_TASK_KEY] = asyncio.create_task(_scan_assistant_forever("wakeups", scan_session_wakeups))
        ctx[_GITHUB_WATCH_TASK_KEY] = asyncio.create_task(
            _scan_assistant_forever("github-watches", partial(scan_github_watches, GitHubWatchBatch()))
        )


async def shutdown(ctx: dict) -> None:
    """关闭 worker 共享连接。"""

    if isinstance(ctx, dict):
        reconciliation_tasks = [
            ctx.pop(_RECONCILIATION_TASK_KEY, None),
            ctx.pop(_JOB_RECONCILIATION_TASK_KEY, None),
            ctx.pop(_RUN_CLEANUP_TASK_KEY, None),
            ctx.pop(_CHECKPOINT_SWEEP_TASK_KEY, None),
            ctx.pop(_WORKSPACE_USAGE_TASK_KEY, None),
            ctx.pop(_WAKEUP_TASK_KEY, None),
            ctx.pop(_INBOX_TASK_KEY, None),
            ctx.pop(_CHANNEL_TASK_KEY, None),
            ctx.pop(_GITHUB_WATCH_TASK_KEY, None),
        ]
        reconciliation_tasks = [task for task in reconciliation_tasks if task is not None]
        for task in reconciliation_tasks:
            task.cancel()
        if reconciliation_tasks:
            await asyncio.gather(*reconciliation_tasks, return_exceptions=True)
    from yuxi.infrastructure.neo4j import close_shared_neo4j_connection
    from yuxi.infrastructure.redis.queue import close_queue_clients

    # ARQ 在 on_shutdown 返回后关闭自己的消费池，单个清理失败不能中断该阶段。
    for component, close in (
        ("queue_clients", close_queue_clients),
        ("neo4j", close_shared_neo4j_connection),
        ("postgres", pg_manager.close),
    ):
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            logger.error(f"Worker shutdown failed: component={component}, error_type={type(exc).__name__}")


async def _reconcile_agent_run_leases_forever() -> None:
    """周期收敛执行状态，各阶段失败不阻断其他调度。"""
    while True:
        await asyncio.sleep(RUN_RECONCILIATION_SECONDS)
        await _reconcile_agent_runs_once()


async def _scan_workspace_usage_forever() -> None:
    """独立于 ARQ 作业槽周期巡检，单轮异常后仍可继续。"""
    while True:
        try:
            async with asyncio.timeout(3600):
                await scan_workspace_usage()
        except Exception:
            logger.exception("个人空间用量巡检未完成")
        await asyncio.sleep(WORKSPACE_USAGE_SCAN_INTERVAL_SECONDS)


async def _reconcile_agent_runs_once() -> None:
    """隔离阶段错误；只有完整成功才续报恢复能力健康。"""
    healthy = True
    for phase, operation in (
        ("expired_leases", reconcile_expired_run_leases),
        ("cooperation_waits", recover_cooperation_waits),
        ("pending_dispatches", recover_pending_dispatches),
        ("scheduled_dispatches", recover_scheduled_dispatches),
        ("due_jobs", claim_and_dispatch_due_jobs),
    ):
        try:
            await operation()
        except Exception:
            healthy = False
            logger.exception("Agent reconciliation failed: phase={}", phase)
    if healthy:
        try:
            await _publish_reconciliation_health()
        except Exception:
            logger.exception("Agent reconciliation health publication failed")


async def _publish_reconciliation_health() -> None:
    """续租 worker 的 AgentRun lease 收敛能力；持续失败后 readiness 自动失效。"""

    await publish_worker_health(
        WORKER_RECONCILIATION_HEALTH_KEY,
        WORKER_ID,
        WORKER_RECONCILIATION_HEALTH_TTL_SECONDS,
    )


async def _reconcile_background_jobs_forever() -> None:
    """周期收敛失联通用 Job，并补发持久 pending 意图。"""
    while True:
        await asyncio.sleep(JOB_RECONCILIATION_SECONDS)
        try:
            reconciled = await reconcile_and_publish_jobs()
            if reconciled:
                logger.warning("Reconciled expired durable jobs: count={}", len(reconciled))
            await _publish_job_reconciliation_health()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.opt(exception=True).error("Failed to reconcile durable jobs")


async def _publish_job_reconciliation_health() -> None:
    """续租 worker 的 后台作业 收敛与 pending 补发能力。"""
    await publish_worker_health(
        JOB_RECONCILIATION_HEALTH_KEY,
        WORKER_ID,
        JOB_RECONCILIATION_HEALTH_TTL_SECONDS,
    )


async def _reconcile_run_cleanups_forever() -> None:
    """独立确认外部资源回收，失败只保留相应 Run 的清理责任。"""
    while True:
        for operation in (reconcile_stopped_trees, reconcile_pending_runtime_cleanups):
            try:
                await operation()
            except Exception:
                logger.exception("Run cleanup reconciliation failed: operation={}", operation.__name__)
        await asyncio.sleep(RUN_RECONCILIATION_SECONDS)


async def _sweep_checkpoint_garbage_if_leader() -> None:
    """每日一个 Redis 槽位锁：多副本只有一个实例执行兜底清扫。"""
    redis = await get_async_redis_client()
    slot = int(time.time() // CHECKPOINT_SWEEP_INTERVAL_SECONDS)
    acquired = await redis.set(
        f"{CHECKPOINT_SWEEP_SLOT_KEY}:{slot}",
        WORKER_ID,
        nx=True,
        ex=CHECKPOINT_SWEEP_INTERVAL_SECONDS * 2,
    )
    if not acquired:
        return
    from yuxi.modules.agents.services.checkpoint_retention import sweep_checkpoint_garbage

    await sweep_checkpoint_garbage()


async def _sweep_checkpoint_garbage_forever() -> None:
    """checkpoint 兜底清扫循环：启动即追一次（补停机欠账），之后每日一次。"""
    while True:
        try:
            await _sweep_checkpoint_garbage_if_leader()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Checkpoint garbage sweep failed")
        await asyncio.sleep(CHECKPOINT_SWEEP_INTERVAL_SECONDS)


async def _scan_assistant_forever(component, scan) -> None:
    """单次异常不终止后续检查。"""
    while True:
        try:
            await scan()
        except Exception:
            logger.exception("Assistant background reconciliation failed: component={}", component)
        await asyncio.sleep(5)
