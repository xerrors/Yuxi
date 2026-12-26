"""停写后把正式 business v3 升级到 v4，补齐助理、收件和条件预约结构。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_business_v4_schema, require_schema_table
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.agents.models.inbox import AgentInbox
from yuxi.modules.agents.models.wakeups import SessionWakeup

SOURCE_SCHEMA_VERSIONS = {"business": 3, "knowledge": 2}
TARGET_SCHEMA_VERSIONS = {"business": 4, "knowledge": 2}


async def upgrade(manager) -> None:
    """在锁内补齐 v4 结构并登记版本；已完成的 v4 库只做校验。"""
    load_models()
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == TARGET_SCHEMA_VERSIONS:
            async with manager.async_engine.connect() as conn:
                await require_business_v4_schema(conn)
            return
        if versions != SOURCE_SCHEMA_VERSIONS:
            raise RuntimeError(f"助理结构升级仅支持正式 business v3、knowledge v2，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await _require_source_structure(conn)
            for model in (Assistant, AgentInbox, SessionWakeup):
                await conn.run_sync(model.__table__.create)
            await require_business_v4_schema(conn)
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"),
                {"version": TARGET_SCHEMA_VERSIONS["business"]},
            )


async def _require_source_structure(conn) -> None:
    """同号开发库没有升级路径：缺少 v3 结构或已含 v4 表时显式失败。"""
    await require_schema_table(conn, "session_commands")
    if await conn.scalar(
        text(
            "SELECT to_regclass('assistants') IS NOT NULL OR to_regclass('agent_inbox') IS NOT NULL "
            "OR to_regclass('session_wakeups') IS NOT NULL"
        )
    ):
        raise RuntimeError("business v3 已包含助理结构，与正式 v3 不符；此开发库没有内置升级路径")


async def main() -> None:
    """在 API、worker 和触发进程停写后运行迁移。"""
    pg_manager.initialize()
    try:
        await upgrade(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
