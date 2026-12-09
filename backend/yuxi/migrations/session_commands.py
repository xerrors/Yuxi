"""离线迁移命令许可与执行器归属。"""

import argparse
import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import PostgresManager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import (
    get_schema_versions,
    require_schema_table,
    require_workspace_schema,
)
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.agents.models.sandbox import SessionCommand


async def upgrade_session_commands(manager):
    """从 9 直接建表，已有命令表的试用库保留旧回执并撤销遗留许可。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        business = versions.get("business")
        if business not in {9, 10, 11, 12} or versions != {"business": business, "knowledge": 2}:
            raise RuntimeError(f"对话命令迁移需要 business 9、10、11 或 12，当前为 {versions}")
        if business == 12:
            return
        await require_workspace_schema(manager)
        load_models()
        async with manager.async_engine.begin() as conn:
            if business == 9:
                await conn.run_sync(lambda sync: SessionCommand.__table__.create(sync))
            else:
                await require_schema_table(conn, "session_commands")
                await _ensure_runner_columns(conn)
                if business == 10:
                    # 现行版本登记命令时不写入旧版交接列。
                    await conn.execute(text("ALTER TABLE session_commands ALTER COLUMN detached SET DEFAULT false"))
            if await conn.scalar(
                text("SELECT EXISTS (SELECT 1 FROM sandbox_commands WHERE kind='model' OR id IN (SELECT id FROM session_commands))")
            ):
                raise RuntimeError("请先排空旧版沙盒命令并确认进程已清理")
            if business == 11 and await conn.scalar(
                text("SELECT EXISTS (SELECT 1 FROM session_commands WHERE status='running' OR cleanup_pending)")
            ):
                raise RuntimeError("请先排空沙盒命令并确认所有进程已清理")
            await conn.execute(
                text(
                    "UPDATE session_commands SET output_incomplete = (status = 'running'), "
                    "status = CASE status WHEN 'starting' THEN 'not_started' ELSE 'unknown' END "
                    "WHERE status IN ('starting', 'running')"
                )
            )
            await _drop_attempt_snapshots(conn)
            await _record_business(conn, 12)


async def downgrade_session_commands(manager):
    """回退到 10 前确认已排空新执行，并保留命令记录与已存输出。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == {"business": 10, "knowledge": 2}:
            return
        if versions != {"business": 12, "knowledge": 2}:
            raise RuntimeError(f"对话命令回滚需要 business 12，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await conn.execute(text("LOCK TABLE session_commands IN ACCESS EXCLUSIVE MODE"))
            if await conn.scalar(
                text("SELECT EXISTS (SELECT 1 FROM session_commands WHERE status IN ('starting', 'running') OR cleanup_pending)")
            ):
                raise RuntimeError("请先排空沙盒命令并确认所有进程已清理")
            # 新库没有旧版游标与交接列，只有降级时才需要创建它们。
            await conn.execute(
                text(
                    "ALTER TABLE session_commands ADD COLUMN IF NOT EXISTS read_position bigint NOT NULL DEFAULT 0, "
                    "ADD COLUMN IF NOT EXISTS last_receipt json, ADD COLUMN IF NOT EXISTS detached boolean NOT NULL DEFAULT false"
                )
            )
            await conn.execute(
                text("UPDATE session_commands SET detached=true WHERE claimed_at IS NOT NULL OR cancel_requested_at IS NOT NULL")
            )
            # 10 会忽略新版结果列。保留退出证据及输出缺口，避免再升级时把残缺输出当成完整结果。
            await _record_business(conn, 10)


async def _drop_attempt_snapshots(conn):
    """清除试用库曾保存的环境快照及随列授予的权限。"""
    await conn.execute(
        text("ALTER TABLE agent_run_attempts DROP COLUMN IF EXISTS command_workdir, DROP COLUMN IF EXISTS command_env_ciphertext")
    )


async def _ensure_runner_columns(conn):
    """在同一事务建立运行时需要的列与有界索引。"""
    await conn.execute(
        text(
            "ALTER TABLE session_commands DROP COLUMN IF EXISTS stop_requested, DROP COLUMN IF EXISTS launch_claimed, "
            "ADD COLUMN IF NOT EXISTS output_position bigint NOT NULL DEFAULT 0, "
            "ADD COLUMN IF NOT EXISTS claimed_at timestamptz, "
            "ADD COLUMN IF NOT EXISTS executor_id varchar(128), ADD COLUMN IF NOT EXISTS cancel_requested_at timestamptz, "
            "ADD COLUMN IF NOT EXISTS output_incomplete boolean NOT NULL DEFAULT false, "
            "ADD COLUMN IF NOT EXISTS process_ref json, ADD COLUMN IF NOT EXISTS cleanup_pending boolean NOT NULL DEFAULT false"
        )
    )
    await conn.execute(text("UPDATE session_commands SET output_position=length(output) WHERE output_position < length(output)"))
    await conn.execute(
        text("CREATE INDEX IF NOT EXISTS ix_session_commands_starting ON session_commands (started_at) WHERE status = 'starting'")
    )
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_session_commands_running ON session_commands (observed_at) "
            "WHERE status = 'running' OR cleanup_pending"
        )
    )


async def _record_business(conn, version: int):
    """仅提交同一事务中已验证的目标版本。"""
    await conn.execute(
        text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"),
        {"version": version},
    )


async def main():
    """使用部署连接执行离线迁移。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--downgrade", action="store_true", help="将 business 12 回滚到 10")
    args = parser.parse_args()
    manager = PostgresManager()
    manager.initialize()
    try:
        if args.downgrade:
            await downgrade_session_commands(manager)
        else:
            await upgrade_session_commands(manager)
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(main())
