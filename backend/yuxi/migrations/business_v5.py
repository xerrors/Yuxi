"""停写后把正式 business v4 升级到 v5，添加助理消息渠道。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_business_v4_schema, require_business_v5_schema
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.channels.models import ChannelBinding, ChannelPairing, ChannelRoute, ChannelWakeup

SOURCE_SCHEMA_VERSIONS = {"business": 4, "knowledge": 2}
TARGET_SCHEMA_VERSIONS = {"business": 5, "knowledge": 2}


async def upgrade(manager) -> None:
    """在停写和迁移锁内为已部署的 v4 库添加渠道表。"""
    load_models()
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == TARGET_SCHEMA_VERSIONS:
            async with manager.async_engine.connect() as conn:
                await require_business_v5_schema(conn)
            return
        if versions != SOURCE_SCHEMA_VERSIONS:
            raise RuntimeError(f"渠道升级仅支持 business v4、knowledge v2，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await require_business_v4_schema(conn)
            for model in (ChannelBinding, ChannelPairing, ChannelRoute, ChannelWakeup):
                await conn.run_sync(model.__table__.create)
            # 固定 v5 的队列结构。后续版本的 ORM 已引用 v6 才存在的交付表。
            await conn.execute(
                text("""
                CREATE TABLE channel_replies (
                    id SERIAL PRIMARY KEY,
                    binding_id VARCHAR(64) NOT NULL REFERENCES channel_bindings(id) ON DELETE CASCADE,
                    message_id VARCHAR(128) NOT NULL, dedup_key VARCHAR(64) UNIQUE NOT NULL, body TEXT,
                    position INTEGER NOT NULL, attempts INTEGER NOT NULL, due_at TIMESTAMPTZ
                )
            """)
            )
            await conn.execute(text("CREATE INDEX ix_channel_replies_pending ON channel_replies (binding_id, id) WHERE due_at IS NOT NULL"))
            await require_business_v5_schema(conn)
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"),
                {"version": TARGET_SCHEMA_VERSIONS["business"]},
            )


async def main() -> None:
    """在 API、worker 和触发进程停写后运行迁移。"""
    pg_manager.initialize()
    try:
        await upgrade(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
