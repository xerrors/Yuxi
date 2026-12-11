"""把 business v10 或 v11 升级到计划任务基线，保留历史。"""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.migrations.schema import schema_migration_lock

SOURCE_VERSION = {"business": 10, "knowledge": 2}
EARLY_PLAN_VERSION = {"business": 11, "knowledge": 2}
TARGET_VERSION = {"business": 12, "knowledge": 2}


async def upgrade(manager) -> None:
    """在一个事务内补充触发策略，并放开新建类计划的项目选择。"""
    async with schema_migration_lock(manager):
        async with manager.async_engine.begin() as conn:
            versions = dict((await conn.execute(text("SELECT domain, version FROM yuxi_schema_migrations"))).all())
            if versions == TARGET_VERSION:
                return
            if versions not in (SOURCE_VERSION, EARLY_PLAN_VERSION):
                raise RuntimeError(f"计划任务升级需要 business v10 或 v11、knowledge v2，当前为 {versions}")

            if versions == SOURCE_VERSION:
                await _add_plan_fields(conn)
            # 计划脚本的早期 v11 部署尚未保存脚本正文。
            await conn.execute(text("ALTER TABLE scheduled_agent_runs ADD COLUMN IF NOT EXISTS script_event_content TEXT"))
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"),
                {"version": TARGET_VERSION["business"]},
            )


async def _add_plan_fields(conn: AsyncConnection) -> None:
    """为 v10 补充计划配置，归类旧派发记录。"""
    await conn.execute(
        text("""
        ALTER TABLE scheduled_agent_jobs
            ALTER COLUMN project_id DROP NOT NULL,
            ADD COLUMN check_script_path VARCHAR(1024),
            ADD COLUMN check_script_digest VARCHAR(64),
            ADD COLUMN last_checked_at TIMESTAMPTZ,
            ADD COLUMN check_error TEXT,
            ADD COLUMN ends_at TIMESTAMPTZ,
            ADD COLUMN max_trigger_count INTEGER,
            ADD COLUMN trigger_count INTEGER NOT NULL DEFAULT 0,
            ADD CONSTRAINT ck_scheduled_agent_jobs_bound_project CHECK (target <> 'this_session' OR project_id IS NOT NULL),
            ADD CONSTRAINT ck_scheduled_agent_jobs_trigger_count
                CHECK (trigger_count >= 0 AND (max_trigger_count IS NULL OR max_trigger_count > 0))
        """)
    )
    await conn.execute(
        text("""
        ALTER TABLE scheduled_agent_runs
            ALTER COLUMN project_id DROP NOT NULL,
            ADD CONSTRAINT ck_scheduled_agent_runs_bound_project CHECK (target <> 'this_session' OR project_id IS NOT NULL)
        """)
    )
    # v10 的失败和取消均发生在登记后的派发阶段。
    await conn.execute(
        text("""
        UPDATE scheduled_agent_runs
        SET status = CASE status WHEN 'failed' THEN 'dispatch_failed' ELSE 'dispatch_cancelled' END
        WHERE status IN ('failed', 'cancelled')
        """)
    )


async def main() -> None:
    """在 API 和 worker 停写后运行计划任务迁移。"""
    pg_manager.initialize()
    try:
        await upgrade(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
