"""将业务库从 3 升到 4，知识库从 2 升到 3。"""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from yuxi.infrastructure.postgres.manager import PostgresManager
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_current_layout
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.agents.models.runs import AgentRunDispatch

SOURCE = {"business": 3, "knowledge": 2}
# 固定本次迁移的目标，避免日后运行版本变化时跳过后续升级。
TARGET = {"business": 4, "knowledge": 3}


async def install_delivery_tables(conn: AsyncConnection) -> None:
    """在调用方的事务中升级两域。旧 Run 没有投递记录时按首次通知处理。"""
    if await conn.scalar(
        text("""
        SELECT 1 FROM background_jobs
        WHERE status IN ('pending','running')
          AND type IN ('knowledge_parse','knowledge_index','knowledge_ingest','knowledge_document_reset','knowledge_graph_index')
        GROUP BY payload->>'kb_id' HAVING count(*) > 1 LIMIT 1
    """)
    ):
        raise RuntimeError("同一知识库有多个未完成的写任务，请在旧版本完成或取消冲突任务后重试")
    await conn.run_sync(AgentRunDispatch.__table__.create)
    await conn.execute(text("ALTER TABLE knowledge_bases ADD COLUMN graph_status VARCHAR(16) NOT NULL DEFAULT 'empty'"))
    await conn.execute(text("ALTER TABLE knowledge_files ADD COLUMN image_attempt VARCHAR(32)"))
    await conn.execute(text("ALTER TABLE knowledge_projection_outbox ADD COLUMN retired_parse JSONB"))
    # 旧版本撤销可能在删到一半时停止。保留现有图谱，涉及未完成清理的库须重新构建。
    await conn.execute(
        text("""
        UPDATE knowledge_bases b
        SET graph_status = CASE WHEN
            EXISTS (SELECT 1 FROM knowledge_projection_outbox o WHERE o.kb_id=b.kb_id AND o.status='pending')
            OR EXISTS (SELECT 1 FROM knowledge_files f WHERE f.kb_id=b.kb_id
                       AND f.projection_status IN ('clear_index','clear_parse','reparse','save_markdown'))
            THEN 'stale' ELSE 'ready' END
        WHERE b.deleted_at IS NULL AND (
            b.additional_params->'graph_build_config' IS NOT NULL
            OR EXISTS (SELECT 1 FROM knowledge_chunks c WHERE c.kb_id=b.kb_id AND (c.graph_indexed OR c.graph_structure_indexed))
            OR EXISTS (SELECT 1 FROM knowledge_graph_entities e WHERE e.kb_id=b.kb_id)
        )
    """)
    )
    await conn.execute(
        text("""
        INSERT INTO knowledge_projection_outbox (event_key,kb_id,aggregate_id,generation,operation,status,created_at,updated_at)
        SELECT 'graph:upgrade:' || kb_id,kb_id,kb_id,0,'graph_cleanup','pending',now(),now()
        FROM knowledge_bases WHERE graph_status='stale'
    """)
    )
    await require_current_layout(conn)
    for domain, version in TARGET.items():
        await conn.execute(
            text("UPDATE yuxi_schema_migrations SET version=:version, applied_at=CURRENT_TIMESTAMP WHERE domain=:domain"),
            {"version": version, "domain": domain},
        )


async def upgrade(manager: PostgresManager) -> None:
    """仅接受已有的业务 3、知识 2 基线。重复执行只校验当前结构。"""
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == TARGET:
            async with manager.async_engine.connect() as conn:
                await require_current_layout(conn)
            return
        if versions != SOURCE:
            raise RuntimeError(f"此升级仅接受 {SOURCE}，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            await install_delivery_tables(conn)


async def main() -> None:
    """离线升级入口，运行服务不执行 DDL。"""
    manager = PostgresManager()
    manager.initialize()
    try:
        await upgrade(manager)
    finally:
        await manager.close()


if __name__ == "__main__":
    asyncio.run(main())
