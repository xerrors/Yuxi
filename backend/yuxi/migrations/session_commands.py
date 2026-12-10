"""离线建立对话命令的持久许可与执行器归属。"""

import argparse
import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import PostgresManager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_workspace_schema
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.agents.models.session_commands import SessionCommand


async def upgrade_session_commands(manager: PostgresManager) -> None:
    """从 business 9 建立独立的对话命令表和启动许可。"""
    source = {"business": 9, "knowledge": 2}
    target = {"business": 10, "knowledge": 2}
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == target:
            return
        if versions != source:
            raise RuntimeError(f"对话命令迁移需要 business 9 和 knowledge 2，当前为 {versions}")
        await require_workspace_schema(manager)
        load_models()
        async with manager.async_engine.begin() as conn:
            # business 9 将 Cube 上的模型命令登记为 process。
            if await conn.scalar(text("SELECT EXISTS (SELECT 1 FROM sandbox_commands WHERE kind = 'process')")):
                raise RuntimeError("请先排空旧版沙盒命令并确认进程已清理")
            await conn.run_sync(lambda sync: SessionCommand.__table__.create(sync))
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version = :version, applied_at = CURRENT_TIMESTAMP WHERE domain = 'business'"),
                {"version": target["business"]},
            )


async def main() -> None:
    """使用部署连接执行离线迁移。"""
    argparse.ArgumentParser(description=__doc__).parse_args()
    manager = PostgresManager()
    manager.initialize()
    try:
        await upgrade_session_commands(manager)
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(main())
