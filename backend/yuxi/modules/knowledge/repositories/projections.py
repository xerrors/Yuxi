"""知识投影写入与清理的 PostgreSQL 并发边界。"""

from contextlib import asynccontextmanager
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeProjectionOutbox


async def invalidate_graph(session: AsyncSession, kb_id: str, *, building: bool = False) -> None:
    """文档变更和图谱暂停一同提交。构建失败也要能回收半成品。"""
    statement = update(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id, KnowledgeBase.deleted_at.is_(None))
    if not building:
        statement = statement.where(KnowledgeBase.graph_status == "ready")
    if await session.scalar(statement.values(graph_status="stale").returning(KnowledgeBase.kb_id)) is None:
        return
    session.add(
        KnowledgeProjectionOutbox(
            event_key=f"graph:{kb_id}:{uuid4().hex}",
            kb_id=kb_id,
            aggregate_id=kb_id,
            generation=0,
            operation="graph_cleanup",
        )
    )


async def acquire_knowledge_projection_lock(session, kb_id: str, *, shared: bool = False):
    """在调用方事务内取得知识投影锁。"""
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(text(f"SELECT {function}(hashtextextended(:key, 0))"), {"key": f"knowledge-projection:{kb_id}"})


@asynccontextmanager
async def knowledge_projection_lock(kb_id: str, *, shared: bool = False):
    """索引持有共享锁，清理持有排他锁；外部写完成前不能宣布清理完成。"""
    async with pg_manager.get_async_session_context() as session:
        await acquire_knowledge_projection_lock(session, kb_id, shared=shared)
        yield


async def try_projection_cleanup_lock(session, kb_id: str) -> bool:
    """已有投影写入时让出本轮，避免阻塞其他库的回收。"""
    return await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"knowledge-projection:{kb_id}"}
    )


async def pending_cleanup_ids(session: AsyncSession) -> list[int]:
    """跳过其他消费者正在处理的记录。"""
    events = KnowledgeProjectionOutbox
    statement = (
        select(events.id)
        .where(events.status == "pending")
        .order_by(events.updated_at, events.id)
        .with_for_update(skip_locked=True)
        .limit(100)
    )
    return list(await session.scalars(statement))


async def claim_cleanup(session: AsyncSession, event_id: int) -> KnowledgeProjectionOutbox | None:
    """候选查询已释放锁，执行前须复核并锁定这一条。"""
    events = KnowledgeProjectionOutbox
    return await session.scalar(select(events).where(events.id == event_id, events.status == "pending").with_for_update(skip_locked=True))
