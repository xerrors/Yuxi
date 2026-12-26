"""停写后增加站内信往来关系。既有来信不推断、不回填。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_business_v7_schema, require_business_v8_schema
from yuxi.migrations.schema import schema_migration_lock

SOURCE_SCHEMA_VERSIONS = {"business": 7, "knowledge": 2}
TARGET_SCHEMA_VERSIONS = {"business": 8, "knowledge": 2}


async def upgrade(manager) -> None:
    """在初始化锁内原子增加可空列和索引，同版本仅校验。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == TARGET_SCHEMA_VERSIONS:
            async with manager.async_engine.connect() as conn:
                await require_business_v8_schema(conn)
            return
        if versions != SOURCE_SCHEMA_VERSIONS:
            raise RuntimeError(f"站内信往来升级仅支持 business v7、knowledge v2，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await require_business_v7_schema(conn)
            # 从 v3 逐级升级时 v4 可能已经按当前模型创建了收件表。
            await conn.execute(
                text("""
                ALTER TABLE agent_inbox
                    ADD COLUMN IF NOT EXISTS reply_to_inbox_id VARCHAR(64),
                    ADD COLUMN IF NOT EXISTS mail_root_id VARCHAR(64)
                """)
            )
            await conn.execute(
                text("""
                CREATE INDEX IF NOT EXISTS ix_agent_inbox_sent
                ON agent_inbox (sender_uid, created_at DESC, id) WHERE sender_uid IS NOT NULL
            """)
            )
            await conn.execute(
                text("""
                CREATE INDEX IF NOT EXISTS ix_agent_inbox_mail_root
                ON agent_inbox (mail_root_id) WHERE mail_root_id IS NOT NULL
            """)
            )
            await require_business_v8_schema(conn)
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
