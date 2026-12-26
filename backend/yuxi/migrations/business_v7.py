"""停写后为旧收件箱增加站内信发件快照，不改写历史来信。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_business_v6_schema, require_business_v7_schema
from yuxi.migrations.schema import schema_migration_lock

SOURCE_SCHEMA_VERSIONS = {"business": 6, "knowledge": 2}
TARGET_SCHEMA_VERSIONS = {"business": 7, "knowledge": 2}


async def upgrade(manager) -> None:
    """在初始化锁内原子增加可空列并登记版本，同版本只做校验。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == TARGET_SCHEMA_VERSIONS:
            async with manager.async_engine.connect() as conn:
                await require_business_v7_schema(conn)
            return
        if versions != SOURCE_SCHEMA_VERSIONS:
            raise RuntimeError(f"助理站内信升级仅支持 business v6、knowledge v2，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await require_business_v6_schema(conn)
            # 从 v3 连续升级时，v4 会按当前 ORM 建立收件表。
            await conn.execute(
                text("""
                ALTER TABLE agent_inbox
                    ADD COLUMN IF NOT EXISTS sender_uid VARCHAR(128),
                    ADD COLUMN IF NOT EXISTS sender_name VARCHAR
            """)
            )
            await require_business_v7_schema(conn)
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"),
                {"version": TARGET_SCHEMA_VERSIONS["business"]},
            )


async def main() -> None:
    """API 和 worker 停写后的离线升级入口。"""
    pg_manager.initialize()
    try:
        await upgrade(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
