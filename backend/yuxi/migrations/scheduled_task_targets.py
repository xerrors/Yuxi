"""升级定时任务的执行位置、单次计划和派发恢复。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import PostgresManager
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_workspace_schema
from yuxi.migrations.schema import schema_migration_lock


async def upgrade_scheduled_task_targets(manager: PostgresManager) -> None:
    """在初始化锁内从 business 8 升级，保留周期计划并修复接收历史。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions not in ({"business": 8, "knowledge": 2}, {"business": 9, "knowledge": 2}):
            raise RuntimeError(f"定时任务执行位置迁移需要 business 8、knowledge 2，当前为 {versions}")
        await require_workspace_schema(manager)
        if versions["business"] == 9:
            return

        async with manager.async_engine.begin() as conn:
            for statement in (
                """ALTER TABLE scheduled_agent_jobs
                   ADD COLUMN target VARCHAR(16) NOT NULL DEFAULT 'new',
                   ADD COLUMN reuse_thread_id VARCHAR(64),
                   ADD COLUMN run_at TIMESTAMPTZ,
                   ALTER COLUMN cron_expression DROP NOT NULL,
                   ALTER COLUMN next_run_at DROP NOT NULL""",
                """ALTER TABLE scheduled_agent_runs
                   ADD COLUMN target VARCHAR(16) NOT NULL DEFAULT 'new',
                   ADD COLUMN retry_after TIMESTAMPTZ,
                   ADD COLUMN dispatch_failures INTEGER NOT NULL DEFAULT 0""",
                "ALTER TABLE scheduled_agent_runs DROP CONSTRAINT uq_scheduled_agent_runs_thread",
                "ALTER TABLE scheduled_agent_runs ALTER COLUMN input_id DROP NOT NULL",
                "CREATE INDEX ix_scheduled_agent_runs_job_thread ON scheduled_agent_runs(job_id, thread_id)",
                """UPDATE scheduled_agent_runs r SET status='submitted', input_id=i.id, error_message=NULL
                   FROM scheduled_agent_jobs j, agent_input_receipts rec JOIN agent_inputs i ON i.id=rec.input_id
                   WHERE j.id=r.job_id AND rec.uid=j.uid AND i.uid=j.uid AND rec.app_id IS NULL AND i.app_id IS NULL
                     AND rec.thread_id=r.thread_id AND i.thread_id=r.thread_id AND rec.idempotency_key=r.id
                     AND i.source='scheduled_agent' AND i.external_id=r.id AND r.status IN ('dispatching','failed','cancelled')""",
                "UPDATE scheduled_agent_runs SET input_id=NULL WHERE status <> 'submitted'",
                """ALTER TABLE scheduled_agent_jobs
                   ADD CONSTRAINT ck_scheduled_agent_jobs_target CHECK (
                     (target = 'new' AND reuse_thread_id IS NULL) OR
                     (target IN ('new_once', 'this_session') AND reuse_thread_id IS NOT NULL)
                   ),
                   ADD CONSTRAINT ck_scheduled_agent_jobs_timing CHECK (
                     (cron_expression IS NOT NULL AND run_at IS NULL AND next_run_at IS NOT NULL) OR
                     (cron_expression IS NULL AND run_at IS NOT NULL AND (next_run_at IS NULL OR next_run_at = run_at))
                   )""",
                """ALTER TABLE scheduled_agent_runs
                   ADD CONSTRAINT ck_scheduled_agent_runs_target CHECK (target IN ('new', 'new_once', 'this_session'))""",
                "UPDATE yuxi_schema_migrations SET version = 9, applied_at = CURRENT_TIMESTAMP WHERE domain = 'business'",
            ):
                await conn.execute(text(statement))


async def main() -> None:
    """使用部署连接执行离线升级。"""
    manager = PostgresManager()
    manager.initialize()
    try:
        await upgrade_scheduled_task_targets(manager)
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(main())
