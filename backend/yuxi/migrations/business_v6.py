"""停写后升级 business v5，保留已有预约、渠道回信与计划历史。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_business_v5_schema, require_business_v6_schema
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.agents.models.wakeups import WAKEUP_CONDITION_SQL, WAKEUP_STATUS_SQL
from yuxi.modules.channels.models import ChannelDelivery

SOURCE_SCHEMA_VERSIONS = {"business": 5, "knowledge": 2}
TARGET_SCHEMA_VERSIONS = {"business": 6, "knowledge": 2}


async def upgrade(manager) -> None:
    """同版本只做结构检查。表、约束和版本号在同一事务里生效。"""
    load_models()
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == TARGET_SCHEMA_VERSIONS:
            async with manager.async_engine.connect() as conn:
                await require_business_v6_schema(conn)
            return
        if versions != SOURCE_SCHEMA_VERSIONS:
            raise RuntimeError(f"助理协作升级仅支持 business v5、knowledge v2，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await require_business_v5_schema(conn)
            await conn.run_sync(ChannelDelivery.__table__.create)
            await conn.execute(
                text("""
                ALTER TABLE channel_replies
                    ALTER COLUMN message_id DROP NOT NULL,
                    ADD COLUMN delivery_message_id INTEGER UNIQUE REFERENCES channel_deliveries(message_id) ON DELETE CASCADE
            """)
            )
            await conn.execute(
                text(f"""
                ALTER TABLE session_wakeups
                    DROP CONSTRAINT ck_session_wakeup_condition,
                    DROP CONSTRAINT ck_session_wakeup_status,
                    ADD CONSTRAINT ck_session_wakeup_condition CHECK ({WAKEUP_CONDITION_SQL}),
                    ADD CONSTRAINT ck_session_wakeup_status CHECK ({WAKEUP_STATUS_SQL})
            """)
            )
            await require_business_v6_schema(conn)
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"),
                {"version": TARGET_SCHEMA_VERSIONS["business"]},
            )


async def main() -> None:
    """API、worker 和调度器停写后的离线入口。"""
    pg_manager.initialize()
    try:
        await upgrade(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
