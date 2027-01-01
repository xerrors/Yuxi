from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from sqlalchemy import String, case, cast, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import with_expression

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.knowledge.file_status import (
    BUSY_FILE_STATUSES,
    INDEX_CLAIM_STATUSES,
    PARSE_CLAIM_STATUSES,
    PENDING_STATUSES,
    FileStatus,
    status_filter_values,
)
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeFile, KnowledgeProjectionOutbox
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.directories import DirectoryRepository
from yuxi.modules.knowledge.repositories.document_resets import RESET_ACTION_LABELS
from yuxi.modules.knowledge.repositories.job_access import (
    DocumentTask,
    FileLeaseLost,
    job_file_ids,
    lock_managed_library,
    require_idle_library,
)
from yuxi.modules.knowledge.repositories.projections import invalidate_graph
from yuxi.modules.knowledge.utils.kb_utils import content_parser_id
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import StateConflictError

# 一次文件过滤最多接受的标识数量。文件名搜索和检索 file_ids 共用。
MAX_FILTER_FILE_IDS = 10_000


def first_matching_fingerprint(records, parser_id: str):
    """候选已按创建时间排序，返回解析器一致的第一条。"""

    for record in records:
        if content_parser_id(getattr(record, "processing_params", None)) == parser_id:
            return record
    return None


# 列表排序只接受这些字段和 ant-design-vue 的方向；未传时保持默认顺序。
_DOCUMENT_SORT_FIELDS = frozenset({"filename", "content_amount", "status", "created_at"})
_DOCUMENT_SORT_ORDERS = frozenset({"ascend", "descend"})
# 文件列表按状态阶段分组排序。未知状态使用最高权重。
_STATUS_SORT_WEIGHTS = (
    ("done", 1),
    ("indexed", 1),
    ("processing", 2),
    ("indexing", 2),
    ("parsing", 2),
    ("waiting", 3),
    ("uploaded", 3),
    ("parsed", 3),
    ("failed", 4),
    ("error_indexing", 4),
    ("error_parsing", 4),
)
_UNKNOWN_STATUS_SORT_WEIGHT = 5


@dataclass(frozen=True, kw_only=True)
class PreparedDocument:
    """发布后的正文与图片指针，以及本次替换需要回收的旧产物。空正文指针表示只保留原件。"""

    markdown_file: str | None
    image_attempt: str | None
    retired_parse: dict[str, str] | None = None
    processing_params: dict | None = None


class KnowledgeFileRepository:
    """知识库文件与目录节点事实的持久化查询、写入与删除登记。"""

    async def get_by_file_id(self, file_id: str, *, include_deleted: bool = False) -> KnowledgeFile | None:
        """只读文件记录。文档详情需要分块标记，请用 get_document。"""
        filters = [KnowledgeFile.file_id == file_id]
        if not include_deleted:
            filters.append(KnowledgeFile.deleted_at.is_(None))
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(select(KnowledgeFile).where(*filters))
            return result.scalar_one_or_none()

    async def get_document(self, kb_id: str, file_id: str) -> KnowledgeFile | None:
        """按知识库和文件标识读取文档详情。"""
        query = self._select_documents_with_chunk_status().where(
            KnowledgeFile.kb_id == kb_id, KnowledgeFile.file_id == file_id, KnowledgeFile.deleted_at.is_(None)
        )
        async with pg_manager.get_async_session_context() as session:
            return await session.scalar(query)

    async def list_documents(
        self,
        *,
        kb_id: str,
        parent_id: str | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 100,
        recursive: bool = False,
        files_only: bool = False,
        sort_by: str | None = None,
        sort_order: str | None = None,
    ) -> tuple[list[KnowledgeFile], int]:
        """按筛选结果整体排序后再分页；非法排序在查询前失败。"""
        page = max(int(page or 1), 1)
        page_size = min(max(int(page_size or 100), 1), 500)
        offset = (page - 1) * page_size
        order_by = self._document_order_by(sort_by, sort_order)
        statuses = status_filter_values(status)
        filters = [KnowledgeFile.kb_id == kb_id, KnowledgeFile.deleted_at.is_(None)]
        # 只有状态筛选允许跨目录递归，目录本身不参与状态筛选。
        if not (recursive and statuses):
            filters.append(KnowledgeFile.parent_id == parent_id if parent_id else KnowledgeFile.parent_id.is_(None))
        if files_only or statuses:
            filters.append(KnowledgeFile.is_folder.is_(False))
        if statuses:
            filters.append(KnowledgeFile.status.in_(statuses))

        return await self._file_page(filters, order_by, offset=offset, limit=page_size)

    async def count_children_by_parent_ids(self, *, kb_id: str, parent_ids: list[str]) -> dict[str, int]:
        if not parent_ids:
            return {}

        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(KnowledgeFile.parent_id, func.count())
                .where(
                    KnowledgeFile.kb_id == kb_id,
                    KnowledgeFile.deleted_at.is_(None),
                    KnowledgeFile.parent_id.in_(parent_ids),
                )
                .group_by(KnowledgeFile.parent_id)
            )
            return {str(parent_id): int(count or 0) for parent_id, count in result.all() if parent_id}

    async def search_files(
        self,
        *,
        kb_id: str,
        filename_query: str | None = None,
        statuses: set[str] | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> tuple[list[KnowledgeFile], int]:
        """按文件名搜索可见文件，目录不参与搜索。"""
        filters = [KnowledgeFile.kb_id == kb_id, KnowledgeFile.deleted_at.is_(None), KnowledgeFile.is_folder.is_(False)]
        if statuses is not None:
            filters.append(KnowledgeFile.status.in_(statuses))

        normalized_query = (filename_query or "").strip().lower()
        if normalized_query:
            escaped_query = self._escape_like_pattern(normalized_query)
            filters.append(func.lower(KnowledgeFile.filename).like(f"%{escaped_query}%", escape="\\"))

        return await self._file_page(
            filters,
            (KnowledgeFile.updated_at.desc(), KnowledgeFile.file_id.asc()),
            offset=max(int(offset or 0), 0),
            limit=min(max(int(limit or 100), 1), 10_000),
        )

    @staticmethod
    async def _file_page(filters: list, order_by: tuple, *, offset: int, limit: int) -> tuple[list[KnowledgeFile], int]:
        """列表和搜索的总数与分页结果使用相同的筛选条件。"""
        async with pg_manager.get_async_session_context() as session:
            total_result = await session.execute(select(func.count()).select_from(KnowledgeFile).where(*filters))
            total = int(total_result.scalar_one() or 0)
            query = KnowledgeFileRepository._select_documents_with_chunk_status().where(*filters)
            result = await session.execute(query.order_by(*order_by).offset(offset).limit(limit))
            return list(result.scalars().all()), total

    @staticmethod
    def _select_documents_with_chunk_status():
        """一次查询取回文件和当前版本的分块标记，列表与详情共用。"""
        return select(KnowledgeFile).options(
            with_expression(KnowledgeFile.has_active_chunks, KnowledgeChunkRepository.has_active_chunks(KnowledgeFile))
        )

    def _document_order_by(self, sort_by: str | None, sort_order: str | None):
        """生成全量排序。filename 两种方向都先排文件夹；其他列文件夹与文件一起排。"""
        field, order = self._normalize_document_sort(sort_by, sort_order)
        if field is None:
            return (
                KnowledgeFile.is_folder.desc(),
                func.lower(KnowledgeFile.filename).asc(),
                KnowledgeFile.created_at.desc(),
                KnowledgeFile.file_id.asc(),
            )

        descending = order == "descend"
        tie = KnowledgeFile.file_id.asc()
        if field == "filename":
            name = func.lower(KnowledgeFile.filename)
            return (KnowledgeFile.is_folder.desc(), name.desc() if descending else name.asc(), tie)
        if field == "content_amount":
            amount = func.coalesce(KnowledgeFile.token_count, 0)
            return (amount.desc() if descending else amount.asc(), tie)
        if field == "created_at":
            created = KnowledgeFile.created_at
            # 缺失时间视为最早。
            created_order = created.desc().nulls_last() if descending else created.asc().nulls_first()
            return (created_order, tie)

        status_weight = case(
            *((KnowledgeFile.status == status, rank) for status, rank in _STATUS_SORT_WEIGHTS),
            else_=_UNKNOWN_STATUS_SORT_WEIGHT,
        )
        return (status_weight.desc() if descending else status_weight.asc(), tie)

    @staticmethod
    def _normalize_document_sort(sort_by: str | None, sort_order: str | None) -> tuple[str | None, str | None]:
        """空排序表示默认顺序；只给字段或方向、或给出未支持的值都拒绝。"""
        field = (sort_by or "").strip() or None
        order = (sort_order or "").strip() or None
        if field is None and order is None:
            return None, None
        if field not in _DOCUMENT_SORT_FIELDS or order not in _DOCUMENT_SORT_ORDERS:
            raise ValueError("Unsupported document sort field or direction")
        return field, order

    async def list_file_ids_by_filename_contains(
        self,
        *,
        kb_id: str,
        filename_pattern: str,
        limit: int = MAX_FILTER_FILE_IDS,
    ) -> list[str]:
        normalized_pattern = filename_pattern.replace("%", "").strip().lower()
        if not normalized_pattern:
            return []

        escaped_pattern = self._escape_like_pattern(normalized_pattern)

        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(KnowledgeFile.file_id)
                .where(
                    KnowledgeFile.kb_id == kb_id,
                    KnowledgeFile.is_folder.is_(False),
                    KnowledgeFile.deleted_at.is_(None),
                    func.lower(KnowledgeFile.filename).like(f"%{escaped_pattern}%", escape="\\"),
                )
                .order_by(KnowledgeFile.file_id.asc())
                .limit(min(max(int(limit or 100), 1), MAX_FILTER_FILE_IDS))
            )
            return [str(file_id) for file_id in result.scalars().all()]

    async def list_live_file_ids(self, *, kb_id: str, file_ids: list[str]) -> list[str]:
        """返回目标知识库中仍然存在的非目录文件。"""

        if not file_ids:
            return []
        async with pg_manager.get_async_session_context() as session:
            result = await session.scalars(
                select(KnowledgeFile.file_id).where(
                    KnowledgeFile.kb_id == kb_id,
                    KnowledgeFile.file_id.in_(file_ids),
                    KnowledgeFile.deleted_at.is_(None),
                    KnowledgeFile.is_folder.is_(False),
                )
            )
            return [str(file_id) for file_id in result.all()]

    async def find_live_file_by_fingerprint(
        self,
        session: AsyncSession,
        *,
        kb_id: str,
        content_hash: str,
        file_size: int,
        parser_id: str,
    ) -> KnowledgeFile | None:
        """在同一知识库内按内容哈希、大小和解析器查找未删除文件。"""

        result = await session.scalars(
            select(KnowledgeFile)
            .where(
                KnowledgeFile.kb_id == kb_id,
                KnowledgeFile.deleted_at.is_(None),
                KnowledgeFile.is_folder.is_(False),
                KnowledgeFile.content_hash == content_hash,
                KnowledgeFile.file_size == file_size,
            )
            .order_by(KnowledgeFile.created_at.asc(), KnowledgeFile.file_id.asc())
        )
        return first_matching_fingerprint(result.all(), parser_id)

    @staticmethod
    def _escape_like_pattern(value: str) -> str:
        """转义 LIKE 通配符；反斜杠必须最先转义，供 escape="\\" 的模糊匹配复用。"""
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def count_documents_by_status(self, session: AsyncSession, kb_id: str, statuses: list[str]) -> int:
        """登记任务时只计数，执行时用同一筛选条件逐页领取。"""
        query = self._documents_by_status(kb_id, statuses).with_only_columns(func.count())
        return await session.scalar(query)

    async def list_file_ids_by_exact_statuses(
        self,
        *,
        kb_id: str,
        operator_id: str,
        statuses: list[str],
        after_file_id: str | None = None,
        limit: int = 500,
    ) -> list[str]:
        normalized_statuses = [status for status in statuses if status]
        if not normalized_statuses:
            return []

        normalized_limit = min(max(int(limit or 100), 1), 500)
        query = self._documents_by_status(kb_id, normalized_statuses)
        if after_file_id:
            query = query.where(KnowledgeFile.file_id > after_file_id)

        async with pg_manager.get_async_session_context() as session:
            await lock_managed_library(session, kb_id, operator_id)
            result = await session.execute(query.order_by(KnowledgeFile.file_id.asc()).limit(normalized_limit))
            return [str(file_id) for file_id in result.scalars().all()]

    @staticmethod
    def _documents_by_status(kb_id: str, statuses: list[str]):
        return select(KnowledgeFile.file_id).where(
            KnowledgeFile.kb_id == kb_id,
            KnowledgeFile.deleted_at.is_(None),
            KnowledgeFile.is_folder.is_(False),
            KnowledgeFile.status.in_(statuses),
        )

    async def exists_by_filename(self, *, kb_id: str, filename: str) -> bool:
        """沿真实父关系解析已有文件的根相对路径。"""
        from yuxi.modules.knowledge.names import source_segments

        segments = source_segments(filename)
        parent_id = None
        async with pg_manager.get_async_session_context() as session:
            for index, segment in enumerate(segments):
                node = await DirectoryRepository().named(session, kb_id, parent_id, segment)
                if node is None:
                    return False
                if index == len(segments) - 1:
                    return not node.is_folder
                if not node.is_folder:
                    return False
                parent_id = node.file_id
        return False

    async def list_active_generations(self, kb_id: str) -> list[tuple[str, int]]:
        """只读取可见文件的 active 代次，供向量库在截取 top-k 前过滤。"""
        async with pg_manager.get_async_session_context() as session:
            rows = await session.execute(
                select(KnowledgeFile.file_id, KnowledgeFile.active_generation)
                .join(KnowledgeBase, KnowledgeBase.kb_id == KnowledgeFile.kb_id)
                .where(
                    KnowledgeFile.kb_id == kb_id,
                    KnowledgeFile.deleted_at.is_(None),
                    KnowledgeBase.deleted_at.is_(None),
                    KnowledgeFile.is_folder.is_(False),
                )
            )
            return [(row.file_id, int(row.active_generation)) for row in rows]

    async def get_chunk_sources_by_file_ids(self, *, kb_id: str, file_ids: list[str]) -> dict[str, dict]:
        """批量读取检索分片的文件来源与总分片数。"""
        normalized_ids = [file_id for file_id in file_ids if file_id]
        if not normalized_ids:
            return {}

        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(
                    KnowledgeFile.file_id,
                    KnowledgeFile.filename,
                    KnowledgeFile.chunk_count,
                    KnowledgeFile.active_generation,
                ).where(
                    KnowledgeFile.kb_id == kb_id,
                    KnowledgeFile.deleted_at.is_(None),
                    KnowledgeFile.file_id.in_(normalized_ids),
                )
            )
            return {
                str(file_id): {
                    "source": str(filename or ""),
                    "chunk_count": int(chunk_count or 0),
                    "active_generation": int(active_generation or 1),
                }
                for file_id, filename, chunk_count, active_generation in result.all()
            }

    async def count_all(self) -> int:
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(select(func.count()).select_from(KnowledgeFile).where(KnowledgeFile.deleted_at.is_(None)))
            return int(result.scalar() or 0)

    async def aggregate_dashboard_stats(self) -> list[tuple[str, int, int, int]]:
        """按文件类型聚合真实文件数、大小与 Chunk 数。"""
        async with pg_manager.get_async_session_context() as session:
            result = await session.execute(
                select(
                    KnowledgeFile.file_type,
                    func.count(KnowledgeFile.file_id),
                    func.coalesce(func.sum(KnowledgeFile.file_size), 0),
                    func.coalesce(func.sum(KnowledgeFile.chunk_count), 0),
                )
                .where(
                    KnowledgeFile.deleted_at.is_(None),
                    or_(KnowledgeFile.is_folder.is_(False), KnowledgeFile.is_folder.is_(None)),
                )
                .group_by(KnowledgeFile.file_type)
            )
            return [
                (str(file_type or "unknown"), int(count or 0), int(size or 0), int(nodes or 0))
                for file_type, count, size, nodes in result.all()
            ]

    async def get_kb_file_stats(self, kb_id: str) -> dict[str, Any]:
        """从 PostgreSQL 读取当前统计，避免文件提交后列表仍引用旧缓存。"""
        async with pg_manager.get_async_session_context() as session:
            return await self.query_kb_file_stats(kb_id, session=session)

    async def refresh_locked_stats(self, session: AsyncSession, kb: KnowledgeBase) -> dict[str, Any]:
        """调用方已取得库锁。先写入本次变更，再汇总同一事务中的文件状态。"""
        await session.flush()
        stats = await self.query_kb_file_stats(kb.kb_id, session=session)
        kb.additional_params = {**(kb.additional_params or {}), "stats": stats}
        return stats

    async def query_kb_file_stats(self, kb_id: str, *, session: AsyncSession) -> dict[str, Any]:
        """一次分组聚合提供同一快照中的全库统计和逐状态计数。"""
        rows = await session.execute(
            select(
                KnowledgeFile.is_folder,
                KnowledgeFile.status,
                func.count().label("n"),
                func.coalesce(func.sum(KnowledgeFile.file_size), 0).label("size"),
                func.coalesce(func.sum(KnowledgeFile.chunk_count), 0).label("chunks"),
                func.coalesce(func.sum(KnowledgeFile.token_count), 0).label("tokens"),
            )
            .where(KnowledgeFile.kb_id == kb_id, KnowledgeFile.deleted_at.is_(None))
            .group_by(KnowledgeFile.is_folder, KnowledgeFile.status)
        )
        stats = dict.fromkeys(["row_count", "file_count", "folder_count", "total_size", "chunk_count", "token_count"], 0)
        counts = {}
        pending = dict.fromkeys(PENDING_STATUSES, 0)
        for row in rows:
            stats["row_count"] += int(row.n)
            if row.is_folder:
                stats["folder_count"] += int(row.n)
                continue
            stats["file_count"] += int(row.n)
            stats["total_size"] += int(row.size)
            stats["chunk_count"] += int(row.chunks)
            stats["token_count"] += int(row.tokens)
            status = row.status or FileStatus.UPLOADED
            counts[status] = counts.get(status, 0) + int(row.n)

            # 旧数据的展示默认值不参与领取。待办与 _documents_by_status 都要求明确的文件标志和原始状态。
            if row.is_folder is False:
                for action, statuses in PENDING_STATUSES.items():
                    if row.status in statuses:
                        pending[action] += int(row.n)
        return {
            **stats,
            "pending_parse_count": pending["parse"],
            "pending_index_count": pending["index"],
            "processing_count": sum(counts.get(status, 0) for status in BUSY_FILE_STATUSES),
            "file_status_counts": counts,
        }

    async def claim_processing(
        self,
        task: DocumentTask,
        *,
        action: str,
        additional_params: dict,
        params: dict | None = None,
        recover_missing_markdown: bool = False,
    ) -> KnowledgeFile:
        """领取与处理参数合并共用一次行锁。入库补解析只允许缺少正文的文件。"""
        from yuxi.modules.knowledge.utils.kb_utils import resolve_processing_params

        async with pg_manager.get_async_session_context() as session:
            record = await self._lock_processing_file(session, task, operation="claim")
            if action == "parse":
                missing = recover_missing_markdown and not record.markdown_file and record.status in INDEX_CLAIM_STATUSES
                if record.status not in PARSE_CLAIM_STATUSES and not missing:
                    raise ValueError(f"文件状态 {record.status} 不支持解析")
                record.status = FileStatus.PARSING
            elif action == "index" and record.status in INDEX_CLAIM_STATUSES and record.markdown_file:
                record.status = FileStatus.INDEXING
            else:
                raise ValueError(f"文件状态 {record.status} 不支持入库")
            record.processing_params = resolve_processing_params(additional_params, record.processing_params, params)
            record.processing_job_id, record.processing_owner = task.job_id, task.worker_id
            record.error_message = None
            return record

    async def publish_markdown(self, task: DocumentTask, *, path: str, attempt: str, retired: dict | None) -> KnowledgeFile:
        """发布正文、撤销旧索引和释放文件在同一事务完成。"""
        async with pg_manager.get_async_session_context() as session:
            record = await self._lock_processing_file(session, task, operation="publish", expected_status=FileStatus.PARSING)
            prepared = PreparedDocument(markdown_file=path, image_attempt=attempt, retired_parse=retired)
            await self.publish_locked_document(session, record, prepared)
            return record

    async def publish_locked_document(self, session: AsyncSession, file: KnowledgeFile, prepared: PreparedDocument) -> None:
        """持有库和文件行锁时替换正文。批量解析按文件提交，单文档操作与作业结果一起提交。"""
        cleanup_scheduled = await self._retire_active_generation(session, file, prepared.retired_parse or None)
        # 首次解析可以沿用初始代次。旧文件即使缺少正文指针，也可能还有分块需要回收。
        if cleanup_scheduled or file.markdown_file or file.building_generation:
            if file.building_generation:
                self.enqueue_generation_cleanup(session, file, file.building_generation)
            file.generation += 1
            file.active_generation = file.generation
            file.building_generation = None
            file.chunk_count = 0
            file.token_count = 0
            file.projection_status = "pending"
            file.projection_error = None

        file.markdown_file = prepared.markdown_file
        file.image_attempt = prepared.image_attempt
        if prepared.processing_params is not None:
            file.processing_params = prepared.processing_params
        file.status = FileStatus.PARSED if file.markdown_file else FileStatus.UPLOADED
        file.error_message = None
        file.processing_job_id = None
        file.processing_owner = None

    async def begin_index_generation(self, task: DocumentTask) -> int:
        """每次尝试申请新代次，已登记回收的代次不可复用。"""
        async with pg_manager.get_async_session_context() as session:
            record = await self._lock_processing_file(session, task, operation="check", expected_status=FileStatus.INDEXING)
            if record.building_generation is not None:
                self.enqueue_generation_cleanup(session, record, int(record.building_generation))
            generation = int(record.generation or 1) + 1
            record.generation = generation
            record.building_generation = generation
            record.projection_status = "building"
            return generation

    async def require_index_write(self, task: DocumentTask, generation: int) -> None:
        """向量生成可能耗时。每批写入前复查租约、授权和待写代次。"""
        async with pg_manager.get_async_session_context() as session:
            record = await self._lock_processing_file(session, task, operation="check", expected_status=FileStatus.INDEXING)
            if record.building_generation != generation:
                raise ValueError("文件的入库代次已改变")

    async def finish_index_generation(self, task: DocumentTask, *, generation: int, chunk_count: int, token_count: int) -> KnowledgeFile:
        """当前执行者在同一事务切换版本、完成入库并登记旧代次清理。"""
        async with pg_manager.get_async_session_context() as session:
            record = await self._lock_processing_file(session, task, operation="publish", expected_status=FileStatus.INDEXING)
            if record.building_generation != generation:
                raise ValueError("文件的入库代次已改变")
            if chunk_count <= 0:
                raise ValueError("不能发布没有分块的索引")
            await self._retire_active_generation(session, record)
            record.active_generation = generation
            record.building_generation = None
            record.status = FileStatus.INDEXED
            record.chunk_count = chunk_count
            record.token_count = token_count
            record.projection_status = "ready"
            record.projection_error = None
            record.error_message = None
            record.processing_job_id = None
            record.processing_owner = None
            return record

    async def fail_processing(self, task: DocumentTask, *, error: str, indexing: bool = False) -> None:
        """执行者只能结束自己领取的文件。"""
        async with pg_manager.get_async_session_context() as session:
            expected = FileStatus.INDEXING if indexing else FileStatus.PARSING
            record = await self._lock_processing_file(session, task, operation="release", expected_status=expected)
            self._fail_locked_file(session, record, error)

    @staticmethod
    async def fail_job_processing_in_session(session, *, job_id: str, error: str) -> int:
        """同事务收敛指定作业拥有的文件中间态与知识库统计。"""
        owned = select(KnowledgeFile).where(
            KnowledgeFile.processing_job_id == job_id,
            KnowledgeFile.status.in_((FileStatus.PARSING, FileStatus.INDEXING)),
        )
        # 先锁库再锁文件。一个作业只锁定正在处理的文件，不加载其余待办。
        libraries = await session.scalars(
            select(KnowledgeBase)
            .where(KnowledgeBase.kb_id.in_(owned.with_only_columns(KnowledgeFile.kb_id)))
            .order_by(KnowledgeBase.kb_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        files = (await session.scalars(owned.with_for_update().execution_options(populate_existing=True))).all()
        for file in files:
            KnowledgeFileRepository._fail_locked_file(session, file, error)
        for kb in libraries:
            await KnowledgeFileRepository().refresh_locked_stats(session, kb)
        return len(files)

    @staticmethod
    async def _lock_processing_file(
        session: AsyncSession,
        task: DocumentTask,
        *,
        operation: Literal["claim", "check", "publish", "release"],
        expected_status: str | None = None,
    ) -> KnowledgeFile:
        """按作业、知识库、账号、文件的顺序加锁。首次领取记下提交人，后续只接受原执行者。"""
        job = await session.scalar(
            select(BackgroundJobRecord)
            .where(
                BackgroundJobRecord.id == task.job_id,
                BackgroundJobRecord.status == "running",
                BackgroundJobRecord.worker_id == task.worker_id,
            )
            .with_for_update()
        )
        if job is None:
            raise FileLeaseLost("文档任务已失去执行权")
        # 撤权或取消后仍须释放本次领取的文件，不能发布产物。
        if operation != "release":
            await KnowledgeFileRepository._authorize_file_job(session, job, task.kb_id, task.file_id, lock_directory=operation == "publish")
        record = await session.scalar(
            select(KnowledgeFile)
            .where(KnowledgeFile.kb_id == task.kb_id, KnowledgeFile.file_id == task.file_id, KnowledgeFile.deleted_at.is_(None))
            .with_for_update()
        )
        if record is None or record.is_folder:
            raise ValueError("待处理文件不存在")
        if operation != "claim" and (
            record.status != expected_status or record.processing_job_id != task.job_id or record.processing_owner != task.worker_id
        ):
            raise FileLeaseLost("文件已不属于本次处理")
        # 等待行锁期间租约可能到期，以拿齐锁后的数据库时间为准。
        if job.lease_expires_at is None or job.lease_expires_at <= await session.scalar(select(func.clock_timestamp())):
            raise FileLeaseLost("文档任务租约已到期")
        if operation == "claim":
            record.updated_by = job.payload["operator_id"]
        return record

    @staticmethod
    async def _authorize_file_job(session, job: BackgroundJobRecord, kb_id: str, file_id: str, *, lock_directory: bool) -> None:
        """只认已领取作业中的提交人和文件范围，兼容旧导入作业的 files 字段。"""
        if job.cancel_requested:
            raise StateConflictError("文档任务已取消")
        payload = job.payload or {}
        if not isinstance(payload, dict) or payload.get("kb_id") != kb_id:
            raise ValueError("文档任务的知识库范围无效")
        if job.type == "knowledge_ingest":
            allowed = file_id in job_file_ids(payload, ingest=True)
        elif job.type in {"knowledge_parse", "knowledge_index"}:
            allowed = payload.get("scope") == "pending" or file_id in job_file_ids(payload)
        else:
            allowed = False
        if not allowed:
            raise ValueError("文档任务的文件范围无效")
        await lock_managed_library(session, kb_id, payload.get("operator_id"), lock_directory=lock_directory)

    @staticmethod
    def _fail_locked_file(session: AsyncSession, record: KnowledgeFile, error: str) -> None:
        """普通失败和失联共用文件锁下的未发布版本，只回收非活动代次。"""
        if record.status == FileStatus.INDEXING:
            generation = record.building_generation
            if generation is not None and generation != record.active_generation:
                KnowledgeFileRepository.enqueue_generation_cleanup(session, record, generation)
            record.building_generation = None
            record.projection_status, record.projection_error = "failed", error
            record.status = FileStatus.ERROR_INDEXING
        else:
            record.status = FileStatus.ERROR_PARSING
        record.error_message = error
        record.processing_job_id = record.processing_owner = None

    async def _retire_active_generation(self, session, file: KnowledgeFile, retired_parse: dict | None = None) -> bool:
        """只为确实存在的旧产物登记回收。登记过的代次不能再次使用。"""
        indexed = await KnowledgeChunkRepository.is_file_indexed(session, file)
        if not indexed and not retired_parse:
            return False
        if indexed:
            await invalidate_graph(session, file.kb_id)
        self.enqueue_generation_cleanup(session, file, file.active_generation, retired_parse=retired_parse, cleanup_index=indexed)
        return True

    @staticmethod
    def enqueue_generation_cleanup(session, record, generation, *, retired_parse: dict | None = None, cleanup_index: bool = True):
        """切换事务持有 File 锁时保存唯一旧代次清理意图。"""
        operation = "generation_cleanup" if cleanup_index else "parse_cleanup"
        session.add(
            KnowledgeProjectionOutbox(
                event_key=f"file:{record.file_id}:g{generation}:{operation}",
                kb_id=record.kb_id,
                aggregate_id=record.file_id,
                generation=generation,
                operation=operation,
                retired_parse=retired_parse,
            )
        )

    @staticmethod
    async def mark_deleted(session: AsyncSession, kb_id: str, file_ids) -> None:
        """持有库锁的调用方提供 ID 或子树查询。锁定整批目标，有忙碌文件则不写入。"""
        await require_idle_library(session, kb_id)
        locked = (
            select(KnowledgeFile.file_id, KnowledgeFile.status)
            .where(KnowledgeFile.kb_id == kb_id, KnowledgeFile.file_id.in_(file_ids), KnowledgeFile.deleted_at.is_(None))
            .order_by(KnowledgeFile.file_id)
            .with_for_update()
            .cte("deletion_scope")
        )
        busy = select(locked.c.file_id).where(locked.c.status.in_(BUSY_FILE_STATUSES))
        deleted = (
            update(KnowledgeFile)
            .where(KnowledgeFile.file_id.in_(select(locked.c.file_id)), ~busy.exists())
            .values(
                deleted_at=utc_now(),
                status=literal(FileStatus.DELETED),
                updated_at=func.now(),
                projection_status="pending",
                projection_error=None,
            )
            .returning(KnowledgeFile.kb_id, KnowledgeFile.file_id, KnowledgeFile.generation, KnowledgeFile.active_generation)
            .cte("deleted_files")
        )
        generation = deleted.c.generation
        events = (
            insert(KnowledgeProjectionOutbox)
            .from_select(
                ["event_key", "kb_id", "aggregate_id", "generation", "operation", "status", "created_at", "updated_at"],
                select(
                    literal("file:") + deleted.c.file_id + ":g" + cast(generation, String) + ":deleted",
                    deleted.c.kb_id,
                    deleted.c.file_id,
                    generation,
                    literal("file_deleted"),
                    literal("pending"),
                    func.now(),
                    func.now(),
                ),
                include_defaults=False,
            )
            .on_conflict_do_nothing(index_elements=["event_key"])
            .cte("deletion_events")
        )
        count = select(func.count()).select_from(deleted).scalar_subquery()
        applied, indexed = (
            await session.execute(select(count, KnowledgeChunkRepository.has_active_chunks(deleted.c)).add_cte(events))
        ).one()
        if indexed:
            await invalidate_graph(session, kb_id)
        if not applied:
            raise StateConflictError("所选文件正在处理或已经不存在，请刷新后重试")

    @staticmethod
    async def offline_references(kb_id: str) -> tuple[set[str], set[str], set[str]]:
        """停服核对原件归属、需跳过的文件和所有指向本库对象的引用。"""
        originals, paused, references = set(), set(), set()
        async with pg_manager.get_async_session_context() as session:
            kb_type = await session.scalar(
                select(KnowledgeBase.kb_type).where(KnowledgeBase.kb_id == kb_id, KnowledgeBase.deleted_at.is_(None))
            )
            if not kb_type or kb_type.lower() != "milvus":
                raise ValueError("找不到指定的本地知识库")
            await require_idle_library(session, kb_id)
            # 旧数据可能存在跨库引用。只保留目标库的键，其他库的指针也参与核对。
            files = KnowledgeFile
            rows = await session.stream(
                select(
                    files.kb_id,
                    files.file_id,
                    files.path,
                    files.minio_url,
                    files.markdown_file,
                    files.deleted_at,
                    files.status,
                    files.processing_job_id,
                    files.projection_status,
                ).execution_options(yield_per=1000)
            )
            async for row in rows:
                if row.kb_id == kb_id:
                    originals.add(row.file_id)
                    if (
                        row.deleted_at
                        or row.processing_job_id
                        or row.status in BUSY_FILE_STATUSES
                        or row.projection_status in RESET_ACTION_LABELS
                    ):
                        paused.add(row.file_id)
                # minio:// 和裸键直接以库 ID 开头，HTTP 地址多一段桶名。
                for pointer in (row.path, row.minio_url, row.markdown_file):
                    if pointer:
                        path = unquote(urlparse(pointer).path).lstrip("/")
                        for key in (path, path.partition("/")[2]):
                            if key.startswith(f"{kb_id}/"):
                                references.add(key)
        return originals, paused, references
