"""为已有部署添加空的对话命令表。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import PostgresManager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_schema_table, require_workspace_schema
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.agents.models.sandbox import SessionCommand


async def upgrade_session_commands(manager):
    """在部署初始化锁中幂等创建记录表，保留已有业务数据。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions not in ({"business": 9, "knowledge": 2}, {"business": 10, "knowledge": 2}):
            raise RuntimeError(f"对话命令迁移需要 business 9 或 10，当前为 {versions}")
        await require_workspace_schema(manager)
        load_models()
        async with manager.async_engine.begin() as conn:
            if versions["business"] == 10:
                await require_schema_table(conn, "session_commands")
            else:
                await conn.run_sync(lambda sync: SessionCommand.__table__.create(sync, checkfirst=True))
                await conn.execute(
                    text("UPDATE yuxi_schema_migrations SET version=10, applied_at=CURRENT_TIMESTAMP WHERE domain='business'")
                )
            await conn.execute(
                text(
                    "ALTER TABLE session_commands ADD COLUMN IF NOT EXISTS output_position bigint NOT NULL DEFAULT 0, "
                    "ADD COLUMN IF NOT EXISTS read_position bigint NOT NULL DEFAULT 0, ADD COLUMN IF NOT EXISTS last_receipt json"
                )
            )
            await conn.execute(text("UPDATE session_commands SET output_position=length(output) WHERE output_position=0 AND output<>''"))
            # 早期开发版 business 10 的停止字段没有服务器默认值，会阻止新的命令登记。
            await conn.execute(text("ALTER TABLE session_commands DROP COLUMN IF EXISTS stop_requested"))


async def main():
    """使用部署连接执行离线升级。"""
    manager = PostgresManager()
    manager.initialize()
    try:
        await upgrade_session_commands(manager)
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(main())
