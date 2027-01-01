from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, delete, exists, func, literal, or_, select, union_all, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.knowledge.file_status import FileStatus
from yuxi.modules.knowledge.models import (
    KnowledgeBase,
    KnowledgeChunk,
    KnowledgeFile,
    KnowledgeGraphEntity,
    KnowledgeGraphEntityMention,
    KnowledgeGraphTriple,
    KnowledgeGraphTripleMention,
)
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.job_access import CheckGraphAccess
from yuxi.shared.errors import InvalidOperationError, ResourceNotFoundError, StateConflictError


async def has_published_graph(kb_id: str) -> bool:
    """判断能否启用图谱增强，不持有锁。实际图查询由 read_snapshot 固定快照。"""
    async with pg_manager.get_async_session_context() as session:
        return await session.scalar(_snapshot_status_query(kb_id)) == "ready"


def _snapshot_status_query(kb_id: str):
    return select(KnowledgeBase.graph_status).where(KnowledgeBase.kb_id == kb_id, KnowledgeBase.deleted_at.is_(None))


class KnowledgeGraphRepository:
    """知识图谱 PG 投影仓储：实体/三元组/提及的持久化查询与写入、向量租约与两阶段构建状态。

    Neo4j 与 Milvus 侧的图谱操作由 graphs/service.py 编排，本类只拥有 PG 投影事实。
    """

    # 向量回填达到该尝试次数后进入 failed 终态，只能经 reconcile 重新入队。
    VECTOR_MAX_ATTEMPTS = 3

    # ─── 构建状态读取与统计 ────────────────────────────────────────

    @staticmethod
    def require_current_snapshot(status: str) -> None:
        """图谱失效后，只有全库重建可以恢复查询和增量写入。"""
        if status not in {"ready", "empty"}:
            raise StateConflictError("图谱已暂停，请重建全库图谱。普通检索仍可用。")

    @staticmethod
    async def lock_snapshot_status(session: AsyncSession, kb_id: str) -> str | None:
        """持有共享行锁至调用方事务结束，防止查询或回收期间切换图谱。"""
        return await session.scalar(_snapshot_status_query(kb_id).with_for_update(read=True))

    @asynccontextmanager
    async def read_snapshot(self, kb_id: str):
        """在一次图查询期间固定快照，空库不触发外部查询。"""
        async with pg_manager.get_async_session_context() as session:
            status = await self.lock_snapshot_status(session, kb_id)
            if status is None:
                raise ResourceNotFoundError("知识库不存在")
            self.require_current_snapshot(status)
            yield session, status == "ready"

    @asynccontextmanager
    async def file_graph_snapshot(self, kb_id: str, file_id: str):
        """锁定文件代次，并以同一 SQL 快照读取结构分块及实体、三元组来源。"""
        async with self.read_snapshot(kb_id) as (session, ready):
            file = await self._lock_file(session, kb_id, file_id)
            if not file or file.is_folder:
                yield None
                return
            if not ready:
                yield [], [], []
                return
            queries = []
            for kind, model, id_column in (
                ("entity", KnowledgeGraphEntityMention, KnowledgeGraphEntityMention.entity_id),
                ("triple", KnowledgeGraphTripleMention, KnowledgeGraphTripleMention.triple_id),
            ):
                queries.append(
                    select(literal(kind), id_column, model.chunk_id)
                    .join(KnowledgeChunk, KnowledgeChunk.chunk_id == model.chunk_id)
                    .where(model.kb_id == kb_id, model.file_id == file_id, KnowledgeChunkRepository.visible_scope())
                )
            queries.append(
                select(literal("chunk"), KnowledgeChunk.chunk_id, KnowledgeChunk.chunk_id).where(
                    KnowledgeChunk.kb_id == kb_id,
                    KnowledgeChunk.file_id == file_id,
                    KnowledgeChunk.graph_structure_indexed.is_(True),
                    KnowledgeChunkRepository.visible_scope(),
                )
            )
            entity_mentions, triple_mentions = [], []
            chunk_ids = set()
            for kind, identifier, chunk_id in await session.execute(union_all(*queries)):
                if kind == "chunk":
                    chunk_ids.add(chunk_id)
                    continue
                target = entity_mentions if kind == "entity" else triple_mentions
                target.append({"id": identifier, "chunk_id": chunk_id})
                chunk_ids.add(chunk_id)
            yield entity_mentions, triple_mentions, list(chunk_ids)

    async def lock_file_for_clear(self, session: AsyncSession, kb_id: str, file_id: str, generation: int) -> None:
        """提交后目标文件可能已删除或切换代次，写入前锁住当前文件并复核范围。"""
        file = await self._lock_file(session, kb_id, file_id)
        if file is None:
            raise ResourceNotFoundError("文件不存在或不属于该知识库")
        if file.active_generation != generation:
            raise StateConflictError("文件代次已改变，请刷新后重试")
        self.require_clearable_file(file)

    @staticmethod
    async def _lock_file(session: AsyncSession, kb_id: str, file_id: str) -> KnowledgeFile | None:
        """查看或撤销文件的图谱贡献前，取得同一库内有效文件的共享锁。"""
        return await session.scalar(
            select(KnowledgeFile)
            .where(KnowledgeFile.kb_id == kb_id, KnowledgeFile.file_id == file_id, KnowledgeFile.deleted_at.is_(None))
            .with_for_update(read=True)
        )

    async def publish_snapshot(self, session: AsyncSession, kb: KnowledgeBase) -> None:
        """持有库锁时核对全部可见分块，未完成不能发布。"""
        query = select(func.count(), func.count().filter(KnowledgeChunk.graph_indexed.is_not(True))).where(
            KnowledgeChunk.kb_id == kb.kb_id, KnowledgeChunkRepository.visible_scope()
        )
        count, pending = (await session.execute(query)).one()
        if kb.graph_status != "stale" or pending:
            raise StateConflictError("图谱未构建完成，请重建全库图谱")
        kb.graph_status = "ready" if count else "empty"

    @staticmethod
    def require_clearable_file(file) -> None:
        """文件图谱撤销只接受有稳定正文的非目录文件。"""
        if file.is_folder:
            raise InvalidOperationError("目录不能清除图谱")
        # failed 是历史入库失败值，与 error_indexing 一样可以清掉已有图谱。
        if file.status not in {FileStatus.PARSED, FileStatus.INDEXED, FileStatus.ERROR_INDEXING, "done", "failed"}:
            raise StateConflictError("文件当前状态不能清除图谱，请等待处理完成")

    async def visible_graph_ids(
        self, kb_id: str, chunk_ids: list[str], entity_ids: list[str], *, session: AsyncSession
    ) -> tuple[set[str], set[str]]:
        """图谱响应仅保留仍有 active 文件依据的节点和边。"""
        chunk_query = select(KnowledgeChunk.chunk_id).where(
            KnowledgeChunk.kb_id == kb_id,
            KnowledgeChunk.chunk_id.in_(chunk_ids),
            KnowledgeChunkRepository.visible_scope(),
        )
        # 实体在任一可见 chunk 中被提及即视为可见。
        entity_query = (
            select(KnowledgeGraphEntityMention.entity_id)
            .join(KnowledgeChunk, KnowledgeChunk.chunk_id == KnowledgeGraphEntityMention.chunk_id)
            .where(
                KnowledgeChunk.kb_id == kb_id,
                KnowledgeGraphEntityMention.entity_id.in_(entity_ids),
                KnowledgeChunkRepository.visible_scope(),
            )
            .distinct()
        )
        chunks = set(await session.scalars(chunk_query)) if chunk_ids else set()
        entities = set(await session.scalars(entity_query)) if entity_ids else set()
        return chunks, entities

    async def graph_counts(self, session: AsyncSession, kb_id: str) -> tuple[int, int, dict[str, int]]:
        """每类记录只统计一次，实体和三元组总量取各向量状态之和。"""
        counts = {"pending": 0, "processing": 0, "indexed": 0, "failed": 0}
        totals = []
        for model in (KnowledgeGraphEntity, KnowledgeGraphTriple):
            rows = await session.execute(
                select(model.vector_status, func.count()).where(model.kb_id == kb_id).group_by(model.vector_status)
            )
            total = 0
            for status, count in rows:
                counts[status] = counts.get(status, 0) + count
                total += count
            totals.append(total)
        return totals[0], totals[1], counts

    async def count_vector_statuses_by_kb_id(self, kb_id: str) -> dict[str, int]:
        """构建过程中读取当前向量队列的进度。"""
        async with pg_manager.get_async_session_context() as session:
            _, _, counts = await self.graph_counts(session, kb_id)
            return counts

    # ─── 投影写入：结构 upsert → 向量认领回填 → 两阶段收尾 ────────

    async def upsert_chunk_graph(
        self,
        *,
        kb_id: str,
        file_id: str,
        chunk_id: str,
        entities: list[dict[str, Any]],
        triples: list[dict[str, Any]],
        check_access: CheckGraphAccess,
    ) -> None:
        """写入分块实体、三元组和提及，同一事务内发布结构并复核执行权。"""
        async with pg_manager.get_async_session_context() as session:
            if entities:
                # content 只是向量载荷输入，实体表没有该列。
                entity_rows = [{key: value for key, value in entity.items() if key != "content"} for entity in entities]
                entity_stmt = insert(KnowledgeGraphEntity).values(entity_rows)
                # 冲突只刷新语义字段，不触碰向量租约列：重复抽取不得重置向量进度。
                await session.execute(
                    entity_stmt.on_conflict_do_update(
                        index_elements=["entity_id"],
                        set_={
                            "name": entity_stmt.excluded.name,
                            "attributes": entity_stmt.excluded.attributes,
                            "updated_at": func.now(),
                        },
                    )
                )
                # 提及幂等插入，重跑同一 chunk 不产生重复关联。
                await session.execute(
                    insert(KnowledgeGraphEntityMention)
                    .values(
                        [
                            {
                                "entity_id": entity["entity_id"],
                                "kb_id": kb_id,
                                "file_id": file_id,
                                "chunk_id": chunk_id,
                            }
                            for entity in entities
                        ]
                    )
                    .on_conflict_do_nothing(index_elements=["entity_id", "chunk_id"])
                )

            if triples:
                # text/extractor_type 是提及级（按 chunk）属性，不落在三元组主表。
                triple_rows = [{key: value for key, value in triple.items() if key not in {"text", "extractor_type"}} for triple in triples]
                triple_stmt = insert(KnowledgeGraphTriple).values(triple_rows)
                await session.execute(
                    triple_stmt.on_conflict_do_update(
                        index_elements=["triple_id"],
                        set_={
                            "content": triple_stmt.excluded.content,
                            "relation_type": triple_stmt.excluded.relation_type,
                            "updated_at": func.now(),
                        },
                    )
                )
                await session.execute(
                    insert(KnowledgeGraphTripleMention)
                    .values(
                        [
                            {
                                "triple_id": triple["triple_id"],
                                "kb_id": kb_id,
                                "file_id": file_id,
                                "chunk_id": chunk_id,
                                "text": triple.get("text"),
                                "extractor_type": triple.get("extractor_type"),
                            }
                            for triple in triples
                        ]
                    )
                    .on_conflict_do_nothing(index_elements=["triple_id", "chunk_id"])
                )

            await session.execute(
                update(KnowledgeChunk)
                .where(KnowledgeChunk.chunk_id == chunk_id)
                .values(graph_structure_indexed=True, ent_ids=[entity["entity_id"] for entity in entities])
            )
            await check_access(session)

    async def claim_vector_records(
        self,
        *,
        kb_id: str,
        record_type: str,
        limit: int,
        lease_seconds: int,
        check_access: CheckGraphAccess,
    ) -> tuple[str, list[dict[str, Any]]]:
        """按租约认领一批待向量化记录，返回锁 token 与向量化载荷。"""
        model, id_field = self._vector_model(record_type)
        now = datetime.now(UTC)
        # 可认领：退避已到期的 pending，或租约过期的 processing（前任崩溃或超时让出）。
        claimable = or_(
            ((model.vector_status == "pending") & or_(model.vector_next_retry_at.is_(None), model.vector_next_retry_at <= now)),
            ((model.vector_status == "processing") & (model.vector_locked_until < now)),
        )
        token = uuid.uuid4().hex
        async with pg_manager.get_async_session_context() as session:
            # FOR UPDATE SKIP LOCKED 让并发构建认领互不重叠的批次；token 保证只有本次持有者能回写状态。
            records = list(
                (
                    await session.execute(
                        select(model)
                        .where(model.kb_id == kb_id, claimable)
                        .order_by(model.id.asc())
                        .limit(max(limit, 1))
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            # 尝试次数在认领时递增，失败回写据此决定退避与终态。
            for record in records:
                record.vector_status = "processing"
                record.vector_attempt_count = int(record.vector_attempt_count or 0) + 1
                record.vector_locked_until = now + timedelta(seconds=lease_seconds)
                record.vector_lock_token = token
                record.vector_last_error = None
            payloads = [self._vector_payload(record_type, record, id_field) for record in records]
            if records:
                await session.flush()
                await check_access(session)
        return token, payloads

    async def mark_vector_records_indexed(
        self,
        *,
        record_type: str,
        record_ids: list[str],
        lock_token: str,
        check_access: CheckGraphAccess,
    ) -> None:
        """向量写入成功：置为 indexed 并释放租约。"""
        if not record_ids:
            return
        model, id_field = self._vector_model(record_type)
        async with pg_manager.get_async_session_context() as session:
            await session.execute(
                update(model)
                .where(id_field.in_(record_ids), model.vector_lock_token == lock_token)
                .values(
                    vector_status="indexed",
                    vector_last_error=None,
                    vector_next_retry_at=None,
                    vector_locked_until=None,
                    vector_lock_token=None,
                )
            )
            await check_access(session)

    async def mark_vector_records_failed(
        self,
        *,
        record_type: str,
        record_ids: list[str],
        lock_token: str,
        error: str,
    ) -> None:
        """向量写入失败：未达最大尝试次数回到 pending 并按次数退避，达到后进入 failed 终态。"""
        if not record_ids:
            return
        model, id_field = self._vector_model(record_type)
        now = datetime.now(UTC)
        async with pg_manager.get_async_session_context() as session:
            # 第 1、2 次失败分别退避 5s/30s；认领时已递增的次数达到上限则不再回到 pending。
            await session.execute(
                update(model)
                .where(id_field.in_(record_ids), model.vector_lock_token == lock_token)
                .values(
                    vector_status=case(
                        (model.vector_attempt_count >= self.VECTOR_MAX_ATTEMPTS, "failed"),
                        else_="pending",
                    ),
                    vector_last_error=error[:4000],
                    vector_next_retry_at=case(
                        (model.vector_attempt_count == 1, now + timedelta(seconds=5)),
                        (model.vector_attempt_count == 2, now + timedelta(seconds=30)),
                        else_=None,
                    ),
                    vector_locked_until=None,
                    vector_lock_token=None,
                )
            )

    async def finalize_graph_indexed_chunks(self, kb_id: str, *, check_access: CheckGraphAccess) -> int:
        """把结构已写入且关联向量全部 indexed 的 chunk 推进为 graph_indexed。"""
        # 收尾条件经提及表关联：任一提及该 chunk 的实体或三元组仍未 indexed，chunk 就不能进入终态。
        entity_not_indexed = exists().where(
            KnowledgeGraphEntityMention.chunk_id == KnowledgeChunk.chunk_id,
            KnowledgeGraphEntity.entity_id == KnowledgeGraphEntityMention.entity_id,
            KnowledgeGraphEntity.vector_status != "indexed",
        )
        triple_not_indexed = exists().where(
            KnowledgeGraphTripleMention.chunk_id == KnowledgeChunk.chunk_id,
            KnowledgeGraphTriple.triple_id == KnowledgeGraphTripleMention.triple_id,
            KnowledgeGraphTriple.vector_status != "indexed",
        )
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                update(KnowledgeChunk)
                .where(
                    KnowledgeChunk.kb_id == kb_id,
                    KnowledgeChunkRepository.visible_scope(),
                    KnowledgeChunk.graph_structure_indexed.is_(True),
                    KnowledgeChunk.graph_indexed.is_not(True),
                    ~entity_not_indexed,
                    ~triple_not_indexed,
                )
                .values(graph_indexed=True)
            )
            await check_access(session)
            return int(result.rowcount or 0)

    # ─── 清理：向量对账重置与整库删除 ─────────────────────

    async def reconcile_vector_records(self, session: AsyncSession, kb_id: str, *, all_vectors: bool) -> int:
        """重置向量记录等待重新索引；all_vectors 时同时撤回 chunk 的 graph_indexed。"""
        now = datetime.now(UTC)
        total = 0
        for model in (KnowledgeGraphEntity, KnowledgeGraphTriple):
            condition = model.kb_id == kb_id
            if not all_vectors:
                # 只重排 failed 与租约过期的 processing，不打断在途批次。
                condition = condition & or_(
                    model.vector_status == "failed",
                    ((model.vector_status == "processing") & (model.vector_locked_until < now)),
                )
            result = await session.execute(
                update(model)
                .where(condition)
                .values(
                    vector_status="pending",
                    vector_attempt_count=0,
                    vector_last_error=None,
                    vector_next_retry_at=None,
                    vector_locked_until=None,
                    vector_lock_token=None,
                )
            )
            total += int(result.rowcount or 0)
        # 撤回第二阶段标记让构建重新收尾；graph_structure_indexed 保留，抽取与结构写入不重跑。
        if all_vectors:
            await session.execute(update(KnowledgeChunk).where(KnowledgeChunk.kb_id == kb_id).values(graph_indexed=False))
        return total

    async def delete_by_kb_id(self, session: AsyncSession, kb_id: str) -> None:
        """删除整库图谱关联，分块与抽取结果由调用方决定是否保留。"""
        for model in (KnowledgeGraphTripleMention, KnowledgeGraphEntityMention, KnowledgeGraphTriple, KnowledgeGraphEntity):
            await session.execute(delete(model).where(model.kb_id == kb_id))

    @staticmethod
    def _vector_model(record_type: str):
        """把向量记录类型映射到投影模型与主键列；未知类型显式拒绝。"""
        if record_type == "entity":
            return KnowledgeGraphEntity, KnowledgeGraphEntity.entity_id
        if record_type == "triple":
            return KnowledgeGraphTriple, KnowledgeGraphTriple.triple_id
        raise ValueError(f"Unsupported graph vector record type: {record_type}")

    @staticmethod
    def _vector_payload(record_type: str, record, id_field) -> dict[str, Any]:
        """投影为向量载荷：实体取规范化名，三元组取 content 并附带端点 ID。"""
        payload = {
            "id": getattr(record, id_field.key),
            "content": record.normalized_name if record_type == "entity" else record.content,
        }
        if record_type == "triple":
            payload.update({"source_id": record.source_entity_id, "target_id": record.target_entity_id})
        return payload
