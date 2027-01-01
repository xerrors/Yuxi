from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.identity.repositories.resource_grants import validate_shared_grants
from yuxi.modules.knowledge.cache import cache_kb_config, delete_cached_kb_config, kb_config_cache_lock
from yuxi.modules.knowledge.errors import KBNameConflictError
from yuxi.modules.knowledge.file_status import FileStatus
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeFile, KnowledgeProjectionOutbox
from yuxi.modules.knowledge.repositories.job_access import lock_library_manager, require_idle_library
from yuxi.shared.datetime import utc_now


class KnowledgeBaseRepository:
    """知识库配置行的读写、统计刷新与缓存一致性维护。"""

    async def name_exists(self, name: str) -> bool:
        """按有效名称唯一索引检查重名，不读取知识库全表。"""
        async with pg_manager.get_async_session_context() as session:
            return bool(
                await session.scalar(
                    select(
                        select(KnowledgeBase.id)
                        .where(
                            func.lower(KnowledgeBase.name) == name.lower(),
                            KnowledgeBase.deleted_at.is_(None),
                        )
                        .exists()
                    )
                )
            )

    async def count_by_type(self) -> list[tuple[str, int]]:
        """按知识库类型聚合数量。"""
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(select(KnowledgeBase.kb_type, func.count(KnowledgeBase.id)).group_by(KnowledgeBase.kb_type))
            return [(str(kb_type or "unknown"), int(count or 0)) for kb_type, count in result.all()]

    async def get_all(self) -> list[KnowledgeBase]:
        """读取全部有效知识库。"""
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(select(KnowledgeBase).where(KnowledgeBase.deleted_at.is_(None)))
            return list(result.scalars().all())

    async def get_by_kb_id(self, kb_id: str, *, include_deleted: bool = False, session: AsyncSession | None = None) -> KnowledgeBase | None:
        """默认只读可见的库，清理任务可复用持有投影锁的事务读取墓碑。"""
        statement = select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id)
        if not include_deleted:
            statement = statement.where(KnowledgeBase.deleted_at.is_(None))
        if session is not None:
            return await session.scalar(statement)
        async with pg_manager.get_async_session_context() as local:
            return await local.scalar(statement)

    async def create(self, data: dict[str, Any]) -> KnowledgeBase:
        """落库并预热配置缓存，名称冲突翻译为领域错误。"""
        kb = KnowledgeBase(**data)
        try:
            async with pg_manager.get_async_session_context() as session:
                kb.share_config = await validate_shared_grants(session, kb.share_config)
                session.add(kb)
        except IntegrityError as error:
            if getattr(error.orig.__cause__, "constraint_name", None) != "uq_knowledge_bases_active_name":
                raise
            raise KBNameConflictError(f"知识库名称 '{kb.name}' 已存在，请使用其他名称") from error
        await cache_kb_config(kb)
        return kb

    async def update(self, kb_id: str, data: dict[str, Any]) -> KnowledgeBase | None:
        """在缓存锁内先失效缓存再更新字段，名称冲突翻译为领域错误。"""
        async with kb_config_cache_lock(kb_id):
            # 先可靠清除旧值；失败时不进入数据库事务。
            await delete_cached_kb_config(kb_id)
            try:
                async with pg_manager.get_async_session_context() as session:
                    result = await session.execute(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
                    kb = result.scalar_one_or_none()
                    if kb is None:
                        return None
                    if "share_config" in data:
                        data = {**data, "share_config": await validate_shared_grants(session, data["share_config"])}
                    for key, value in data.items():
                        setattr(kb, key, value)
            except IntegrityError as error:
                if getattr(error.orig.__cause__, "constraint_name", None) != "uq_knowledge_bases_active_name":
                    raise
                raise KBNameConflictError(f"知识库名称 '{data.get('name')}' 已存在，请使用其他名称") from error
            return kb

    async def merge_query_params_options(self, kb_id: str, params: dict[str, Any]) -> KnowledgeBase | None:
        """在行锁内合并知识库查询参数，避免并发部分更新互相覆盖。"""
        async with kb_config_cache_lock(kb_id):
            await delete_cached_kb_config(kb_id)
            async with pg_manager.get_async_session_context() as session:
                statement = select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id).with_for_update()
                result = await session.execute(statement)
                kb = result.scalar_one_or_none()
                if kb is None:
                    return None

                query_params = dict(kb.query_params or {})
                options = dict(query_params.get("options") or {})
                options.update(params)
                query_params["options"] = options
                kb.query_params = query_params
            return kb

    async def refresh_stats(self, kb_id: str) -> KnowledgeBase | None:
        """在行锁内从文件聚合刷新统计，保留其他附加参数。"""
        from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository

        async with kb_config_cache_lock(kb_id):
            async with pg_manager.get_async_session_context() as session:
                statement = select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id).with_for_update()
                result = await session.execute(statement)
                kb = result.scalar_one_or_none()
                if kb is None:
                    return None

                await KnowledgeFileRepository().refresh_locked_stats(session, kb)
            return kb

    async def mark_deleted(self, kb_id: str, *, operator_id: str) -> None:
        """整库清理覆盖所有文件。目录和文件一起隐藏，只登记一条整库事件。"""
        async with kb_config_cache_lock(kb_id):
            await delete_cached_kb_config(kb_id)
            async with pg_manager.get_async_session_context() as session:
                kb = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id).with_for_update())
                if kb is None:
                    return
                await lock_library_manager(session, kb, operator_id)
                await require_idle_library(session, kb_id)
                kb.deleted_at = kb.deleted_at or utc_now()
                await session.execute(
                    insert(KnowledgeProjectionOutbox)
                    .values(
                        event_key=f"knowledge_base:{kb_id}:deleted",
                        kb_id=kb_id,
                        aggregate_id=kb_id,
                        generation=1,
                        operation="knowledge_base_deleted",
                    )
                    .on_conflict_do_nothing(index_elements=["event_key"])
                )
                await session.execute(
                    update(KnowledgeFile)
                    .where(KnowledgeFile.kb_id == kb_id, KnowledgeFile.deleted_at.is_(None))
                    .values(deleted_at=kb.deleted_at, status=FileStatus.DELETED, projection_status="pending", projection_error=None)
                )

    async def purge(self, kb_id: str, *, session: AsyncSession) -> None:
        """软删除已清空配置缓存。整库事件确认时，由外键级联删除文件、分块和图谱记录。"""
        deleted = await session.scalar(
            delete(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id, KnowledgeBase.deleted_at.is_not(None)).returning(KnowledgeBase.id)
        )
        if deleted is None:
            raise ValueError("未找到已删除的知识库")
