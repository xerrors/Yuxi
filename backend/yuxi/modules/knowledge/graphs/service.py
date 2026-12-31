"""Milvus 知识库图谱服务：编排实体抽取、图写入、向量索引与 PPR 检索。

Cypher 与图存储字段、PPR 参数语义、graph_structure_indexed → graph_indexed
两阶段构建状态是对外契约。本服务只做编排：PG 投影归 repositories/graphs.py，
Milvus 向量细节归 milvus_graph_vector_store.py，Cypher 模板归 graph_utils.py。
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import nullcontext
from typing import Any

from yuxi.infrastructure.filesystem import await_io
from yuxi.infrastructure.neo4j import (
    Neo4jConnectionManager,
    get_shared_neo4j_connection,
    neo4j_read,
    neo4j_write,
    safe_neo4j_label,
)
from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.models import JobPermissionDenied
from yuxi.modules.knowledge.cache import delete_cached_kb_config, kb_config_cache_lock
from yuxi.modules.knowledge.graphs.extractors import GraphExtractor, GraphExtractorFactory, normalize_extraction_result
from yuxi.modules.knowledge.graphs.graph_utils import (
    build_graph_payload,
    compute_entity_id,
    compute_triple_id,
    cypher_merge_chunk,
    cypher_merge_entity_mention,
    cypher_merge_relation,
    normalize_entity_name,
)
from yuxi.modules.knowledge.graphs.milvus_graph_vector_store import MilvusGraphVectorStore
from yuxi.modules.knowledge.repositories.bases import KnowledgeBaseRepository
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.graphs import KnowledgeGraphRepository
from yuxi.modules.knowledge.repositories.job_access import (
    CheckGraphAccess,
    lock_managed_library,
    require_current_manager,
    require_idle_library,
)
from yuxi.modules.knowledge.repositories.projections import invalidate_graph, knowledge_projection_lock
from yuxi.modules.knowledge.storage.offload import run_graph_rank_io, run_milvus_query_io, run_neo4j_query_io
from yuxi.shared.datetime import utc_isoformat
from yuxi.shared.errors import ResourceNotFoundError

GRAPH_CONFIG_KEY = "graph_build_config"
GRAPH_TASK_TYPE = "knowledge_graph_index"
# 数据库游标每次预取的 chunk 数量边界，只控制查询频率和单页内存，不限制 LLM 并发。
# 实际 LLM 并发只由 extractor_options.concurrency_count 决定；预取量会按其两倍动态计算后落在此范围内。
GRAPH_BUILD_FETCH_MIN_SIZE = 100
GRAPH_BUILD_FETCH_MAX_SIZE = 1000
# 构建任务 INFO 汇总日志与前端进度更新间隔；单个 chunk 的耗时明细使用 DEBUG 日志。
GRAPH_BUILD_LOG_INTERVAL_SECONDS = 5.0
# 单轮向 Milvus 认领并写入的图向量记录数；租约须覆盖最慢一轮嵌入写入，超时后记录可被重新认领。
GRAPH_VECTOR_BATCH_SIZE = 100
GRAPH_VECTOR_LEASE_SECONDS = 300
# 空闲探测的节流间隔：写入侧刚唤醒时短暂停顿，避免高频小批写入。
GRAPH_VECTOR_FLUSH_INTERVAL_SECONDS = 0.2
# 单 chunk 抽取的最大尝试次数与前两次重试的退避间隔。
GRAPH_EXTRACTION_MAX_ATTEMPTS = 3
GRAPH_EXTRACTION_RETRY_DELAYS_SECONDS = (2.0, 10.0)


class KnowledgeGraphService:
    def __init__(
        self,
        *,
        kb_id: str | None = None,
        kb_repo: KnowledgeBaseRepository | None = None,
        chunk_repo: KnowledgeChunkRepository | None = None,
        graph_repo: KnowledgeGraphRepository | None = None,
        graph_vector_store: MilvusGraphVectorStore | None = None,
        neo4j_connection: Neo4jConnectionManager | None = None,
    ):
        self.kb_id = kb_id
        self.kb_repo = kb_repo or KnowledgeBaseRepository()
        self.chunk_repo = chunk_repo or KnowledgeChunkRepository()
        self.graph_repo = graph_repo or KnowledgeGraphRepository()
        self._graph_vector_store = graph_vector_store
        self._graph_vector_store_lock = asyncio.Lock()
        self._connection = neo4j_connection

    @property
    def connection(self) -> Neo4jConnectionManager:
        if self._connection is None:
            self._connection = get_shared_neo4j_connection()
        return self._connection

    @property
    def graph_vector_store(self) -> MilvusGraphVectorStore:
        if self._graph_vector_store is None:
            self._graph_vector_store = MilvusGraphVectorStore()
        return self._graph_vector_store

    async def get_graph_vector_store(self) -> MilvusGraphVectorStore:
        """首次构造在线程中落定；取消前完成缓存赋值，避免重复构造。"""
        if self._graph_vector_store is not None:
            return self._graph_vector_store
        async with self._graph_vector_store_lock:
            if self._graph_vector_store is None:
                await await_io(run_milvus_query_io(lambda: self.graph_vector_store))
        return self._graph_vector_store

    @property
    def driver(self):
        return self.connection.driver

    # ─── 配置与构建状态 ────────────────────────────────────────────

    async def get_status(self, kb_id: str, *, job_tracker: Any = None) -> dict[str, Any]:
        """先读取作业进度，配置、可见分块和图谱计数使用同一数据库快照。"""
        build_job_status = None
        build_job_progress = 0
        if job_tracker is not None:
            latest_job = await job_tracker.find_job_by_payload(
                job_type=GRAPH_TASK_TYPE,
                payload_match={"kb_id": kb_id},
                statuses=None,
            )
            if latest_job:
                build_job_status, build_job_progress = self._project_build_job(latest_job)

        async with pg_manager.get_async_session_context() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            kb = await self._get_milvus_kb(kb_id, session=session)
            config = (kb.additional_params or {}).get(GRAPH_CONFIG_KEY) or {}
            total, indexed, structured, extraction_counts = await self.chunk_repo.graph_progress(session, kb_id)
            if kb.graph_status == "ready":
                entities, relationships, vector_counts = await self.graph_repo.graph_counts(session, kb_id)
            else:
                indexed = structured = entities = relationships = 0
                vector_counts = {"pending": 0, "processing": 0, "indexed": 0, "failed": 0}
        return {
            "kb_id": kb_id,
            "kb_type": kb.kb_type,
            "configured": bool(config),
            "locked": bool(config.get("locked")),
            "config": self._public_config(config),
            "total_chunks": total,
            "graph_status": kb.graph_status,
            "pending_chunks": total - indexed,
            "indexed_chunks": indexed,
            "structured_chunks": structured,
            "extraction_counts": extraction_counts,
            "vector_counts": vector_counts,
            "entity_count": entities,
            "relationship_count": relationships,
            "build_job_status": build_job_status,
            "build_job_progress": build_job_progress,
        }

    async def configure(
        self,
        kb_id: str,
        extractor_type: str,
        extractor_options: dict[str, Any],
        created_by: str,
    ) -> dict:
        kb = await self._get_milvus_kb(kb_id)
        additional_params = dict(kb.additional_params or {})
        existing_config = additional_params.get(GRAPH_CONFIG_KEY) or {}
        normalized_extractor_type = (extractor_type or "").lower()
        if existing_config.get("locked"):
            existing_extractor_type = (existing_config.get("extractor_type") or "").lower()
            if normalized_extractor_type != existing_extractor_type:
                raise ValueError("图谱抽取器类型已锁定，只能修改模型、Schema 等抽取参数")

        extractor_options = extractor_options or {}
        if normalized_extractor_type == "llm" and extractor_options.get("prompt"):
            raise ValueError("LLM 图谱抽取器不支持自定义完整 Prompt，请使用 schema 配置抽取约束")
        GraphExtractorFactory.create(normalized_extractor_type, extractor_options)
        config = {
            "locked": True,
            "extractor_type": normalized_extractor_type,
            "extractor_options": extractor_options,
            "created_at": existing_config.get("created_at") or utc_isoformat(),
            "created_by": existing_config.get("created_by") or created_by,
        }
        if existing_config.get("locked"):
            config["updated_at"] = utc_isoformat()
            config["updated_by"] = created_by
        additional_params[GRAPH_CONFIG_KEY] = config
        await self.kb_repo.update(kb_id, {"additional_params": additional_params})
        return config

    async def get_failed_chunk_samples(self, kb_id: str, limit: int = 10) -> dict[str, Any]:
        await self._get_milvus_kb(kb_id)
        samples = await self.chunk_repo.list_graph_extraction_failed_samples(kb_id, limit)
        return {"kb_id": kb_id, "samples": samples}

    # ─── 图谱构建：抽取 → 结构写入 → 向量索引 ─────────────────────

    async def build_pending_chunks(self, kb_id: str, *, context, reconcile_mode: str | None = None) -> dict[str, Any]:
        """先提交暂停标记再改外部图。快照只随作业成功终态发布。"""
        operator_id = context.payload.get("operator_id")

        async def check_access(session=None) -> None:
            async with pg_manager.get_async_session_context() if session is None else nullcontext(session) as db:
                await context.raise_if_cancelled(session=db)
                await require_current_manager(db, kb_id, operator_id)

        rebuild = False

        async def prepare(session, _record):
            nonlocal rebuild
            kb = await lock_managed_library(session, kb_id, operator_id, lock_directory=True)
            self._get_locked_config(kb.additional_params or {})
            if reconcile_mode:
                self.graph_repo.require_current_snapshot(kb.graph_status)
            rebuild = kb.graph_status == "stale"
            await invalidate_graph(session, kb_id, building=True)

        async with knowledge_projection_lock(kb_id):
            await context.run_owned_transaction(prepare, check_cancelled=True)
            reset_records = 0
            if rebuild or reconcile_mode:
                async with pg_manager.get_async_session_context() as session:
                    await lock_managed_library(session, kb_id, operator_id)
                    await context.raise_if_cancelled(session=session)
                    if rebuild:
                        await self._clear_snapshot(session, kb_id)
                    else:
                        all_vectors = reconcile_mode == "all_vectors"
                        reset_records = await self.graph_repo.reconcile_vector_records(session, kb_id, all_vectors=all_vectors)
                        if all_vectors:
                            store = await self.get_graph_vector_store()
                            await context.raise_if_cancelled(session=session)
                            await await_io(asyncio.to_thread(store.drop_graph_collections, kb_id))
                    await context.raise_if_cancelled(session=session)

            result = await self._build_pending_chunks(kb_id, context=context, check_access=check_access)
            if reconcile_mode:
                result["reconcile"] = {"kb_id": kb_id, "mode": reconcile_mode, "reset_records": reset_records}
            return result

    async def _build_pending_chunks(self, kb_id: str, *, context, check_access: CheckGraphAccess) -> dict[str, Any]:
        """按当前可见分块的抽取结果写图和向量。"""
        await check_access()
        kb = await self._get_milvus_kb(kb_id)
        config = self._get_locked_config(kb.additional_params or {})
        extractor_options = self._runtime_extractor_options(config)
        extractor = GraphExtractorFactory.create(config["extractor_type"], extractor_options)
        worker_count = self._get_worker_count(config)
        total_pending = await self.chunk_repo.count_graph_pending_by_kb_id(kb_id)
        processed = 0
        extraction_failed = 0
        write_failed = 0
        extraction_completed = 0
        write_completed = 0
        active_extractions = 0
        fetch_size = max(GRAPH_BUILD_FETCH_MIN_SIZE, min(worker_count * 2, GRAPH_BUILD_FETCH_MAX_SIZE))
        extraction_queue: asyncio.Queue[Any | None] = asyncio.Queue(maxsize=max(worker_count * 2, 1))
        write_queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=max(worker_count * 2, 1))
        reporter_stop = asyncio.Event()
        structure_done = asyncio.Event()
        vector_wakeup = asyncio.Event()
        started_at = time.monotonic()

        logger.info(f"图谱构建开始 kb_id={kb_id} pending={total_pending} extraction_concurrency={worker_count} fetch_size={fetch_size}")

        async def put_queue_item(queue: asyncio.Queue, item) -> None:
            while True:
                await check_access()
                try:
                    await asyncio.wait_for(queue.put(item), timeout=0.5)
                    return
                except TimeoutError:
                    continue

        async def extraction_worker(worker_index: int) -> None:
            nonlocal active_extractions, extraction_completed, extraction_failed
            while True:
                chunk = await extraction_queue.get()
                try:
                    if chunk is None:
                        return
                    await check_access()
                    active_extractions += 1
                    extraction_started_at = time.monotonic()
                    try:
                        await self._get_chunk_extraction_result(kb_id, chunk, extractor, check_access=check_access)
                        await put_queue_item(write_queue, chunk.chunk_id)
                    except JobPermissionDenied:
                        raise
                    except Exception as exc:
                        extraction_failed += 1
                        logger.error(f"Chunk 图谱抽取失败 kb_id={kb_id} chunk_id={chunk.chunk_id} worker={worker_index}: {exc}")
                    finally:
                        active_extractions -= 1
                        extraction_completed += 1
                        logger.debug(
                            f"Chunk 图谱抽取结束 kb_id={kb_id} chunk_id={chunk.chunk_id} "
                            f"worker={worker_index} duration={time.monotonic() - extraction_started_at:.2f}s"
                        )
                finally:
                    extraction_queue.task_done()

        async def write_worker() -> None:
            nonlocal processed, write_failed, write_completed
            while True:
                chunk_id = await write_queue.get()
                try:
                    if chunk_id is None:
                        return
                    await check_access()
                    chunk = await self.chunk_repo.get_by_chunk_id(chunk_id)
                    if chunk is None:
                        raise ValueError(f"图谱写入找不到 chunk: {chunk_id}")
                    extraction_result = await self._get_chunk_extraction_result(kb_id, chunk, extractor, check_access=check_access)
                    await check_access()
                    write_started_at = time.monotonic()
                    entities, triples = await await_io(asyncio.to_thread(self.write_chunk_graph, kb_id, chunk, extraction_result))
                    await check_access()
                    await self.graph_repo.upsert_chunk_graph(
                        kb_id=kb_id,
                        file_id=chunk.file_id,
                        chunk_id=chunk.chunk_id,
                        entities=entities,
                        triples=triples,
                        check_access=check_access,
                    )
                    vector_wakeup.set()
                    processed += 1
                    logger.debug(
                        f"Chunk 图谱写入结束 kb_id={kb_id} chunk_id={chunk.chunk_id} "
                        f"entities={len(entities)} triples={len(triples)} "
                        f"duration={time.monotonic() - write_started_at:.2f}s"
                    )
                except JobPermissionDenied:
                    raise
                except Exception as exc:
                    write_failed += 1
                    logger.error(f"Chunk 图谱写入失败 kb_id={kb_id} chunk_id={chunk_id}: {exc}")
                finally:
                    if chunk_id is not None:
                        write_completed += 1
                    write_queue.task_done()

        async def index_vector_batch(record_type: str) -> int:
            lock_token, records = await self.graph_repo.claim_vector_records(
                kb_id=kb_id,
                record_type=record_type,
                limit=GRAPH_VECTOR_BATCH_SIZE,
                lease_seconds=GRAPH_VECTOR_LEASE_SECONDS,
                check_access=check_access,
            )
            if not records:
                return 0
            record_ids = [record["id"] for record in records]
            try:
                graph_vector_store = await self.get_graph_vector_store()
                await graph_vector_store.upsert_graph_records(
                    kb_id=kb_id,
                    embedding_model_spec=kb.embedding_model_spec,
                    record_type=record_type,
                    records=records,
                    check_access=check_access,
                )
                await check_access()
                await self.graph_repo.mark_vector_records_indexed(
                    record_type=record_type,
                    record_ids=record_ids,
                    lock_token=lock_token,
                    check_access=check_access,
                )
            except (asyncio.CancelledError, JobPermissionDenied) as exc:
                # 只释放本次领取的记录。撤权和失租不能阻止归还已有的向量租约。
                await self.graph_repo.mark_vector_records_failed(
                    record_type=record_type,
                    record_ids=record_ids,
                    lock_token=lock_token,
                    error=str(exc) or "cancelled",
                )
                raise
            except Exception as exc:
                await self.graph_repo.mark_vector_records_failed(
                    record_type=record_type,
                    record_ids=record_ids,
                    lock_token=lock_token,
                    error=str(exc),
                )
                logger.error(f"图谱向量索引失败 kb_id={kb_id} type={record_type} count={len(records)}: {exc}")
            return len(records)

        async def vector_worker() -> None:
            while True:
                await check_access()
                counts = await await_io(
                    asyncio.gather(
                        index_vector_batch("entity"),
                        index_vector_batch("triple"),
                        return_exceptions=True,
                    )
                )
                for count in counts:
                    if isinstance(count, BaseException):
                        raise count
                entity_count, triple_count = counts
                if entity_count or triple_count:
                    # 本轮处理过记录：先把已达成两阶段的 chunk 推进到 graph_indexed，再继续捞取
                    await self.graph_repo.finalize_graph_indexed_chunks(kb_id, check_access=check_access)
                    continue

                # 无可认领记录：结构全部写完且向量不再有 pending/processing 才能收尾
                vector_counts = await self.graph_repo.count_vector_statuses_by_kb_id(kb_id)
                if structure_done.is_set() and not vector_counts["pending"] and not vector_counts["processing"]:
                    await self.graph_repo.finalize_graph_indexed_chunks(kb_id, check_access=check_access)
                    return
                # 等写入侧唤醒；1s 超时兜底，轮询重新认领租约过期的记录
                vector_wakeup.clear()
                try:
                    await asyncio.wait_for(vector_wakeup.wait(), timeout=1.0)
                except TimeoutError:
                    pass
                if vector_wakeup.is_set():
                    await asyncio.sleep(GRAPH_VECTOR_FLUSH_INTERVAL_SECONDS)

        async def report_progress() -> None:
            while True:
                try:
                    await asyncio.wait_for(reporter_stop.wait(), timeout=GRAPH_BUILD_LOG_INTERVAL_SECONDS)
                except TimeoutError:
                    pass

                elapsed = max(time.monotonic() - started_at, 0.001)
                extraction_rate = extraction_completed / elapsed
                vector_counts = await self.graph_repo.count_vector_statuses_by_kb_id(kb_id)
                message = (
                    f"图谱构建：抽取 {extraction_completed}/{total_pending} "
                    f"(活跃 {active_extractions}/{worker_count})，写入 {write_completed}/{total_pending}，"
                    f"向量待处理 {vector_counts['pending'] + vector_counts['processing']}，"
                    f"向量失败 {vector_counts['failed']}，抽取失败 {extraction_failed}，"
                    f"写入失败 {write_failed}，抽取吞吐 {extraction_rate:.2f} chunk/s"
                )
                logger.info(f"kb_id={kb_id} {message}")
                # 进度权重：抽取 40 + 结构写入 20 + 向量完成 35，起点与终点各预留 5
                extraction_progress = extraction_completed / max(total_pending, 1) * 40.0
                structure_progress = write_completed / max(total_pending, 1) * 20.0
                pending = await self.chunk_repo.count_graph_pending_by_kb_id(kb_id)
                newly_indexed = max(total_pending - pending, 0)
                vector_progress = newly_indexed / max(total_pending, 1) * 35.0
                await context.set_progress(5.0 + min(extraction_progress + structure_progress + vector_progress, 95.0), message)
                if reporter_stop.is_set():
                    return

        extraction_workers = [
            asyncio.create_task(extraction_worker(index + 1), name=f"graph-extractor-{index + 1}") for index in range(worker_count)
        ]
        writer_task = asyncio.create_task(write_worker(), name="graph-writer")
        vector_task = asyncio.create_task(vector_worker(), name="graph-vector-indexer")
        reporter_task = asyncio.create_task(report_progress(), name="graph-progress-reporter")

        try:
            after_id = 0
            while True:
                await check_access()
                chunks = await self.chunk_repo.list_graph_pending_by_kb_id(kb_id, fetch_size, after_id=after_id)
                if not chunks:
                    break
                for chunk in chunks:
                    after_id = chunk.id
                    if getattr(chunk, "graph_structure_indexed", False):
                        # 结构已写入、只差向量索引：跳过抽取与写入，唤醒向量轮次（重入恢复路径）
                        extraction_completed += 1
                        write_completed += 1
                        vector_wakeup.set()
                    elif chunk.extraction_result:
                        # 已有抽取结果（上次运行中断），直接进入写入队列
                        extraction_completed += 1
                        await put_queue_item(write_queue, chunk.chunk_id)
                    else:
                        await put_queue_item(extraction_queue, chunk)

            for _ in extraction_workers:
                await put_queue_item(extraction_queue, None)
            await asyncio.gather(*extraction_workers)
            await put_queue_item(write_queue, None)
            await writer_task
            structure_done.set()
            vector_wakeup.set()
            await vector_task
        except BaseException:
            for task in [*extraction_workers, writer_task, vector_task]:
                task.cancel()
            await asyncio.gather(*extraction_workers, writer_task, vector_task, return_exceptions=True)
            raise
        finally:
            reporter_stop.set()
            await asyncio.gather(reporter_task, return_exceptions=True)

        remaining = await self.chunk_repo.count_graph_pending_by_kb_id(kb_id)
        vector_counts = await self.graph_repo.count_vector_statuses_by_kb_id(kb_id)
        logger.info(
            f"图谱构建结束 kb_id={kb_id} success={processed} extraction_failed={extraction_failed} "
            f"write_failed={write_failed} remaining={remaining} "
            f"duration={time.monotonic() - started_at:.2f}s"
        )
        result = {
            "kb_id": kb_id,
            "success": max(total_pending - remaining, 0),
            "failed": extraction_failed + write_failed,
            "extraction_failed": extraction_failed,
            "write_failed": write_failed,
            "remaining": remaining,
            "vector_failed": vector_counts["failed"],
        }
        if remaining or extraction_failed or write_failed or vector_counts["failed"]:
            raise RuntimeError(
                f"图谱构建执行异常：chunk_incomplete={remaining}, extraction_failed={extraction_failed}, "
                f"write_failed={write_failed}, vector_failed={vector_counts['failed']}"
            )
        return result

    async def _get_chunk_extraction_result(
        self, kb_id: str, chunk, extractor: GraphExtractor, *, check_access: CheckGraphAccess
    ) -> dict[str, Any]:
        """返回 chunk 的标准化抽取结果：已有结果直接复用，失败状态先复位再重试。"""
        extractor_type = extractor.extractor_type
        if chunk.extraction_result:
            return normalize_extraction_result(chunk.extraction_result, extractor_type)

        details = getattr(chunk, "graph_extraction_details", None) or {}
        if details.get("status") == "failed":
            await self.chunk_repo.mark_graph_extraction_pending(chunk.chunk_id, check_access=check_access)

        for attempt in range(1, GRAPH_EXTRACTION_MAX_ATTEMPTS + 1):
            await check_access()
            try:
                extraction_result = await extractor.extract(chunk.content)
                await check_access()
                normalized_result = normalize_extraction_result(extraction_result, extractor_type)
                await self.chunk_repo.update_extraction_result(chunk.chunk_id, normalized_result, attempt, check_access=check_access)
                return normalized_result
            except JobPermissionDenied:
                raise
            except Exception as exc:
                if attempt >= GRAPH_EXTRACTION_MAX_ATTEMPTS:
                    await check_access()
                    await self.chunk_repo.mark_graph_extraction_failed(chunk.chunk_id, attempt, str(exc), check_access=check_access)
                    raise
                delay = GRAPH_EXTRACTION_RETRY_DELAYS_SECONDS[attempt - 1]
                logger.warning(
                    f"Chunk 图谱抽取重试 kb_id={kb_id} chunk_id={chunk.chunk_id} "
                    f"attempt={attempt}/{GRAPH_EXTRACTION_MAX_ATTEMPTS} delay={delay:.1f}s: {exc}"
                )
                await asyncio.sleep(delay)

        raise RuntimeError(f"Chunk 图谱抽取未返回结果: {chunk.chunk_id}")

    @staticmethod
    def _get_worker_count(config: dict[str, Any]) -> int:
        if (config.get("extractor_type") or "").lower() != "llm":
            return 1
        try:
            worker_count = int((config.get("extractor_options") or {}).get("concurrency_count") or 1)
        except (TypeError, ValueError):
            return 1
        return max(1, min(worker_count, 1000))

    @staticmethod
    def _runtime_extractor_options(config: dict[str, Any]) -> dict[str, Any]:
        options = dict(config.get("extractor_options") or {})
        options.pop("prompt", None)
        return options

    def write_chunk_graph(
        self,
        kb_id: str,
        chunk,
        normalized_result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """将单个 chunk 的抽取结果写入 Neo4j。"""
        label = safe_neo4j_label(kb_id)
        graph_payload = build_graph_payload(normalized_result)
        extractor_type = graph_payload["metadata"].get("extractor_type", "unknown")
        entities = graph_payload["entities"]
        relations = graph_payload["relations"]
        entity_records = self._build_entity_records(kb_id, entities)
        entity_record_by_local_id = {entity["id"]: record for entity, record in zip(entities, entity_records, strict=True)}
        triple_records = self._build_triple_records(kb_id, relations, entity_record_by_local_id, extractor_type)
        content_preview = (chunk.content or "")[:300]

        # 预构建 Cypher 模板（同一 chunk 内复用）
        merge_chunk_cypher = cypher_merge_chunk(label)
        merge_entity_cypher = cypher_merge_entity_mention(label)
        merge_relation_cypher = cypher_merge_relation(label)

        def query(tx):
            # 1. MERGE Chunk 节点
            tx.run(
                merge_chunk_cypher,
                chunk_id=chunk.chunk_id,
                file_id=chunk.file_id,
                kb_id=kb_id,
                chunk_index=chunk.chunk_index,
                content_preview=content_preview,
                start_char_pos=chunk.start_char_pos,
                end_char_pos=chunk.end_char_pos,
            )

            # 2. MERGE Entity 节点 + Chunk→Entity (MENTIONS)；写入参数直接取自 PG 投影记录
            for entity_record in entity_records:
                tx.run(
                    merge_entity_cypher,
                    chunk_id=chunk.chunk_id,
                    file_id=chunk.file_id,
                    kb_id=kb_id,
                    entity_id=entity_record["entity_id"],
                    normalized_name=entity_record["normalized_name"],
                    entity_label=entity_record["label"],
                    name=entity_record["name"],
                    attributes=json.dumps(entity_record["attributes"], ensure_ascii=False),
                )

            # 3. MERGE Entity→Entity (RELATION) 边；triple_id 与关系类型复用 PG 投影记录的取值
            for relation, triple_record in zip(relations, triple_records, strict=True):
                source_record = entity_record_by_local_id[relation["source"]]
                target_record = entity_record_by_local_id[relation["target"]]
                tx.run(
                    merge_relation_cypher,
                    kb_id=kb_id,
                    chunk_id=chunk.chunk_id,
                    file_id=chunk.file_id,
                    source_name=source_record["normalized_name"],
                    source_label=source_record["label"],
                    target_name=target_record["normalized_name"],
                    target_label=target_record["label"],
                    relation_type=triple_record["relation_type"],
                    triple_id=triple_record["triple_id"],
                    text=triple_record["text"],
                    extractor_type=triple_record["extractor_type"],
                )

        neo4j_write(self.driver, query)
        return entity_records, triple_records

    def _build_entity_records(self, kb_id: str, entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
        records = []
        for entity in entities:
            label = entity.get("label") or "Entity"
            normalized_name = normalize_entity_name(entity["text"])
            entity_id = compute_entity_id(kb_id, normalized_name, label)
            records.append(
                {
                    "entity_id": entity_id,
                    "kb_id": kb_id,
                    "normalized_name": normalized_name,
                    "label": label,
                    "name": entity["text"],
                    "attributes": entity.get("attributes") or [],
                    "content": normalized_name,
                }
            )
        return records

    def _build_triple_records(
        self,
        kb_id: str,
        relations: list[dict[str, Any]],
        entity_record_by_local_id: dict[str, dict[str, Any]],
        extractor_type: str,
    ) -> list[dict[str, Any]]:
        records = []
        for relation in relations:
            source_record = entity_record_by_local_id[relation["source"]]
            target_record = entity_record_by_local_id[relation["target"]]
            relation_type = relation.get("label") or "RELATED_TO"
            triple_id = compute_triple_id(
                kb_id,
                source_record["normalized_name"],
                source_record["label"],
                relation_type,
                target_record["normalized_name"],
                target_record["label"],
            )
            content = f"{source_record['normalized_name']} → {relation_type} → {target_record['normalized_name']}"
            records.append(
                {
                    "triple_id": triple_id,
                    "kb_id": kb_id,
                    "source_entity_id": source_record["entity_id"],
                    "target_entity_id": target_record["entity_id"],
                    "relation_type": relation_type,
                    "content": content,
                    "text": relation["text"],
                    "extractor_type": extractor_type,
                }
            )
        return records

    # ─── 图谱检索：子图查询与 PPR 排序 ─────────────────────────────

    async def query_nodes(
        self,
        kb_id: str | None = None,
        *,
        keyword: str = "",
        max_depth: int = 1,
        max_nodes: int = 50,
        exclude_chunk: bool = False,
        file_id: str | None = None,
    ) -> dict[str, Any]:
        effective_kb_id = kb_id or self.kb_id
        if not effective_kb_id:
            return {"nodes": [], "edges": []}

        label = safe_neo4j_label(effective_kb_id)
        if file_id is not None:
            # 知识库和文件的共享行锁覆盖本次查询。
            async with self.graph_repo.file_graph_snapshot(effective_kb_id, file_id) as snapshot:
                if snapshot is None:
                    raise ResourceNotFoundError("文件不存在")
                entity_mentions, triple_mentions, chunk_ids = snapshot
                if not entity_mentions and (exclude_chunk or not chunk_ids):
                    return {"nodes": [], "edges": []}
                result = await run_neo4j_query_io(
                    self._query_file_nodes_sync,
                    effective_kb_id,
                    label,
                    keyword,
                    max_nodes,
                    max_depth,
                    exclude_chunk,
                    entity_mentions,
                    triple_mentions,
                    chunk_ids,
                )
                mention_pairs = {(m["id"], m["chunk_id"]) for m in entity_mentions}
                for node in result["nodes"]:
                    properties = node["properties"]
                    if properties.get("entity_id") and (properties["entity_id"], properties.get("source_chunk_id")) not in mention_pairs:
                        node["properties"] = {
                            key: properties[key] for key in ("entity_id", "normalized_name", "label", "kb_id") if key in properties
                        }
                        node["name"] = properties.get("normalized_name", node["name"])
                        node["normalized"]["name"] = node["name"]
                return result

        async with self.graph_repo.read_snapshot(effective_kb_id) as (session, ready):
            if not ready:
                return {"nodes": [], "edges": []}
            result = await run_neo4j_query_io(
                self._query_nodes_sync,
                effective_kb_id,
                label,
                keyword,
                max_nodes,
                max_depth,
                exclude_chunk,
            )
            return await self._filter_visible_subgraph(effective_kb_id, result, session=session)

    def _query_file_nodes_sync(
        self,
        kb_id: str,
        label: str,
        keyword: str,
        limit: int,
        max_depth: int,
        exclude_chunk: bool,
        entity_mentions: list[dict[str, str]],
        triple_mentions: list[dict[str, str]],
        chunk_ids: list[str],
    ) -> dict[str, Any]:
        """先按 PG 来源约束 Neo4j 路径，再限制结果数量。"""
        entity_ids = list({m["id"] for m in entity_mentions})
        node_scope = "(node.entity_id IN $entity_ids OR node.chunk_id IN $chunk_ids)"
        if exclude_chunk:
            node_scope = "node.entity_id IN $entity_ids"
        seed_scope = node_scope.replace("node.", "n.")
        keyword_scope = "true"
        if keyword and keyword != "*":
            keyword_scope = """(
                toLower(CASE WHEN n.entity_id IS NOT NULL AND NOT any(mention IN $entity_mentions WHERE
                    mention.id = n.entity_id AND mention.chunk_id = n.source_chunk_id)
                    THEN coalesce(n.normalized_name, '') ELSE coalesce(n.name, '') END) CONTAINS toLower($keyword)
                OR toLower(coalesce(n.content_preview, '')) CONTAINS toLower($keyword)
                OR toLower(coalesce(n.chunk_id, '')) CONTAINS toLower($keyword))"""
        depth = min(max(max_depth, 1), 3)
        query = f"""
        MATCH (n:MilvusKB:`{label}`)
        WHERE {seed_scope} AND {keyword_scope}
        WITH n LIMIT $limit
        WITH collect(n) AS seeds
        UNWIND seeds AS seed
        OPTIONAL MATCH p = (seed)-[*1..{depth}]-(m:MilvusKB:`{label}`)
        WHERE all(node IN nodes(p) WHERE node:MilvusKB AND node:`{label}` AND {node_scope})
          AND all(rel IN relationships(p) WHERE
            (type(rel) = 'MENTIONS' AND any(mention IN $entity_mentions WHERE
                mention.id = endNode(rel).entity_id AND mention.chunk_id = rel.chunk_id
                AND startNode(rel).chunk_id = rel.chunk_id))
            OR (type(rel) = 'RELATION' AND any(mention IN $triple_mentions WHERE
                mention.id = rel.triple_id AND mention.chunk_id = rel.chunk_id)))
        WITH seeds, p LIMIT $path_limit
        WITH seeds, collect(p) AS paths
        RETURN seeds + reduce(path_nodes = [], path IN paths | path_nodes + nodes(path)) AS nodes,
               reduce(path_edges = [], path IN paths | path_edges + relationships(path)) AS edges
        """
        with self.driver.session() as session:
            record = session.run(
                query,
                keyword=keyword,
                limit=limit,
                path_limit=max(limit, 1) * 10,
                entity_ids=entity_ids,
                chunk_ids=chunk_ids,
                entity_mentions=entity_mentions,
                triple_mentions=triple_mentions,
            ).single()
            return self._process_subgraph_record(record, limit, kb_id) if record else {"nodes": [], "edges": []}

    def _query_nodes_sync(
        self,
        kb_id: str,
        label: str,
        keyword: str,
        limit: int,
        max_depth: int,
        exclude_chunk: bool,
    ) -> dict[str, Any]:
        with self.driver.session() as session:
            query_params: dict[str, Any] = {
                "keyword": keyword,
                "limit": limit,
            }
            if max_depth > 0:
                # 多跳深度封顶 3，防止变长路径在 Neo4j 侧发散
                max_depth = min(max_depth, 3)
                query_params["path_limit"] = max(limit, 1) * 10
            result = session.run(
                self._build_query(label, keyword, max_depth, exclude_chunk),
                **query_params,
            )
            if max_depth <= 0:
                return self._process_query_result(result, limit, kb_id, exclude_chunk)
            record = result.single()
            if not record:
                return {"nodes": [], "edges": []}
            return self._process_subgraph_record(record, limit, kb_id)

    async def query_seed_subgraph(
        self,
        kb_id: str,
        *,
        entity_ids: list[str],
        max_nodes: int,
    ) -> dict[str, Any]:
        if not entity_ids:
            return {"nodes": [], "edges": []}
        seed_entity_ids = list(dict.fromkeys(entity_ids))
        label = safe_neo4j_label(kb_id)
        # 先按路径预算取样，再在库内只保留 max_nodes 个节点，按路径顺序保留种子和邻居；边只取保留节点之间的关系。
        cypher = f"""
        MATCH (seed:Entity:MilvusKB:`{label}`)
        WHERE seed.entity_id IN $entity_ids
        MATCH p = (seed)-[*1..2]-(n:MilvusKB:`{label}`)
        WITH p LIMIT $path_limit
        WITH collect(p) AS paths
        CALL (paths) {{
            UNWIND range(0, size(paths) - 1) AS path_idx
            WITH path_idx, nodes(paths[path_idx]) AS path_nodes
            UNWIND range(0, size(path_nodes) - 1) AS node_idx
            WITH path_nodes[node_idx] AS node, min([path_idx, node_idx]) AS first_position
            ORDER BY first_position
            LIMIT $max_nodes
            RETURN collect(node) AS graph_nodes
        }}
        CALL (paths, graph_nodes) {{
            UNWIND paths AS path
            UNWIND relationships(path) AS rel
            WITH DISTINCT rel
            WHERE startNode(rel) IN graph_nodes AND endNode(rel) IN graph_nodes
            LIMIT $max_edges
            RETURN collect(rel) AS edges
        }}
        RETURN graph_nodes AS nodes, edges
        """
        async with self.graph_repo.read_snapshot(kb_id) as (session, ready):
            if not ready:
                return {"nodes": [], "edges": []}
            result = await run_neo4j_query_io(self._query_seed_subgraph_sync, kb_id, cypher, seed_entity_ids, max_nodes)
            return await self._filter_visible_subgraph(kb_id, result, session=session)

    def _query_seed_subgraph_sync(
        self,
        kb_id: str,
        cypher: str,
        entity_ids: list[str],
        max_nodes: int,
    ) -> dict[str, Any]:
        with self.driver.session() as session:
            node_limit = max(max_nodes, 1)
            record = session.run(
                cypher,
                entity_ids=entity_ids,
                path_limit=node_limit * 4,
                max_nodes=node_limit,
                max_edges=self._edge_limit(max_nodes),
            ).single()
            if not record:
                return {"nodes": [], "edges": []}
            return self._process_subgraph_record(record, max_nodes, kb_id)

    async def query_and_rank_chunks_by_ppr(
        self,
        kb_id: str,
        seed_weights: dict[str, float],
        *,
        max_nodes: int,
        top_k: int,
        damping: float,
    ) -> list[tuple[str, float]]:
        if not seed_weights:
            return []
        subgraph = await self.query_seed_subgraph(
            kb_id,
            entity_ids=list(seed_weights.keys()),
            max_nodes=max_nodes,
        )
        return await run_graph_rank_io(self.rank_chunks_by_ppr, subgraph, seed_weights, top_k=top_k, damping=damping)

    @staticmethod
    def rank_chunks_by_ppr(
        subgraph: dict[str, Any],
        seed_weights: dict[str, float],
        *,
        top_k: int,
        damping: float,
    ) -> list[tuple[str, float]]:
        nodes = subgraph.get("nodes") or []
        edges = subgraph.get("edges") or []
        if not nodes:
            return []

        import networkx as nx

        node_ids = [node["id"] for node in nodes]
        index_by_id = {node_id: index for index, node_id in enumerate(node_ids)}
        edge_indices = [
            (index_by_id[edge["source_id"]], index_by_id[edge["target_id"]])
            for edge in edges
            if edge.get("source_id") in index_by_id and edge.get("target_id") in index_by_id
        ]
        if not edge_indices:
            return []

        # networkx 节点 id 直接用节点索引（与 igraph 的 reset 向量语义对齐）。
        graph = nx.Graph()
        graph.add_nodes_from(range(len(nodes)))
        graph.add_edges_from(edge_indices)
        reset = [0.0] * len(nodes)
        chunk_node_indexes: list[tuple[int, str]] = []
        for index, node in enumerate(nodes):
            properties = node.get("properties") or {}
            if node.get("type") == "Chunk" and properties.get("chunk_id"):
                chunk_node_indexes.append((index, properties["chunk_id"]))
                continue
            entity_id = properties.get("entity_id")
            if entity_id in seed_weights:
                reset[index] = seed_weights[entity_id]

        reset_total = sum(reset)
        if reset_total <= 0 or not chunk_node_indexes:
            return []
        reset = [value / reset_total for value in reset]
        # networkx 的 personalization 必须覆盖全部节点（缺节点会抛错），0 值节点贡献为 0；
        # 默认 dangling=None 时跳转分布使用 personalization，与 igraph 的 reset 语义一致。
        personalization = {index: value for index, value in enumerate(reset)}
        scores = nx.pagerank(graph, alpha=min(max(damping, 0.1), 0.99), personalization=personalization)
        ranked = sorted(
            ((chunk_id, float(scores[index])) for index, chunk_id in chunk_node_indexes),
            key=lambda item: item[1],
            reverse=True,
        )
        return ranked[:top_k]

    async def get_labels(self, kb_id: str | None = None) -> list[str]:
        effective_kb_id = kb_id or self.kb_id
        if not effective_kb_id:
            return []
        label = safe_neo4j_label(effective_kb_id)

        cypher = f"""
        MATCH (n:MilvusKB:`{label}`)
        UNWIND labels(n) AS node_label
        WITH DISTINCT node_label
        WHERE node_label <> 'MilvusKB' AND node_label <> $kb_id
        RETURN node_label
        ORDER BY node_label
        """
        async with self.graph_repo.read_snapshot(effective_kb_id) as (_, ready):
            if not ready:
                return []
            records = await run_neo4j_query_io(self._get_labels_sync, cypher, effective_kb_id)
            return [record["node_label"] for record in records]

    def _get_labels_sync(self, cypher: str, kb_id: str) -> list[Any]:
        return neo4j_read(self.driver, cypher, kb_id=kb_id)

    async def get_stats(self, kb_id: str | None = None) -> dict[str, Any]:
        effective_kb_id = kb_id or self.kb_id
        if not effective_kb_id:
            return {"total_nodes": 0, "total_edges": 0, "entity_types": []}
        label = safe_neo4j_label(effective_kb_id)

        stats_cypher = f"""
        MATCH (n:MilvusKB:`{label}`)
        WITH count(n) AS node_count
        OPTIONAL MATCH (:MilvusKB:`{label}`)-[r]->(:MilvusKB:`{label}`)
        RETURN node_count, count(r) AS edge_count
        """
        label_cypher = f"""
        MATCH (n:Entity:MilvusKB:`{label}`)
        WITH n.label AS entity_label, count(*) AS count
        RETURN entity_label, count
        ORDER BY count DESC
        """
        async with self.graph_repo.read_snapshot(effective_kb_id) as (_, ready):
            if not ready:
                return {"total_nodes": 0, "total_edges": 0, "entity_types": []}
            return await run_neo4j_query_io(self._get_stats_sync, stats_cypher, label_cypher)

    def _get_stats_sync(self, stats_cypher: str, label_cypher: str) -> dict[str, Any]:
        with self.driver.session() as session:
            stats = session.run(stats_cypher).single()
            label_stats = session.run(label_cypher)
            return {
                "total_nodes": stats["node_count"] if stats else 0,
                "total_edges": stats["edge_count"] if stats else 0,
                "entity_types": [{"type": row["entity_label"], "count": row["count"]} for row in label_stats],
            }

    # ─── 运维：重置、向量对账与删除 ───────────────────────────────

    async def reset(self, kb_id: str, *, operator_id: str, clear_extraction_result: bool, clear_config: bool) -> dict[str, Any]:
        """撤销和清理登记一起提交。外部图由后台回收，重建也会先清除旧图。"""
        cache_lock = kb_config_cache_lock(kb_id) if clear_config else nullcontext()
        async with cache_lock, pg_manager.get_async_session_context() as session:
            kb = await lock_managed_library(session, kb_id, operator_id, lock_directory=True)
            await require_idle_library(session, kb_id)
            if clear_config:
                await delete_cached_kb_config(kb_id)
                params = dict(kb.additional_params or {})
                params.pop(GRAPH_CONFIG_KEY, None)
                kb.additional_params = params
            await invalidate_graph(session, kb_id)
            reset_chunks = await self.chunk_repo.reset_graph_state(session, kb_id, clear_extraction_result=clear_extraction_result)
        return {
            "message": "图谱构建状态已重置",
            "status": "success",
            "reset_chunks": reset_chunks,
            "clear_extraction_result": clear_extraction_result,
            "clear_config": clear_config,
        }

    async def cleanup_stale_graph(self, kb_id: str, *, session) -> None:
        """回收任务已取得投影锁。跳过新图，避开作业写完到发布之间的间隙。"""
        if await self.graph_repo.lock_snapshot_status(session, kb_id) != "stale":
            return
        await require_idle_library(session, kb_id)
        await self._clear_snapshot(session, kb_id)

    async def _clear_snapshot(self, session, kb_id: str) -> None:
        """重建和回收共用整库清理，保留普通检索所需的分块与向量。"""
        await self.delete_graph(kb_id)
        await self.graph_repo.delete_by_kb_id(session, kb_id)
        await self.chunk_repo.reset_graph_state(session, kb_id, clear_extraction_result=False)

    async def delete_graph(self, kb_id: str) -> None:
        """清除 Neo4j 节点和图向量。取消时也要等待本次写操作结束后再释放投影锁。"""
        store = await self.get_graph_vector_store()

        def delete_projections() -> None:
            label = safe_neo4j_label(kb_id)
            # 兼容只有库标签的旧节点。已有归属时，即使标签重复也不能删掉其他库的节点。
            scope = f"MATCH (n:MilvusKB:`{label}`) WHERE n.kb_id IS NULL OR n.kb_id = $kb_id "
            with self.driver.session() as session:
                session.run(scope + "CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS", kb_id=kb_id).consume()
            store.drop_graph_collections(kb_id)

        await await_io(asyncio.to_thread(delete_projections))

    # ─── 内部辅助：校验、投影与 Cypher/结果处理 ────────────────────

    async def _get_milvus_kb(self, kb_id: str, *, session=None):
        kb = await self.kb_repo.get_by_kb_id(kb_id, session=session)
        if kb is None:
            raise ValueError(f"知识库 {kb_id} 不存在")
        if (kb.kb_type or "").lower() != "milvus":
            raise ValueError("仅 Milvus 知识库支持独立图谱构建")
        return kb

    def _get_locked_config(self, additional_params: dict[str, Any]) -> dict[str, Any]:
        config = additional_params.get(GRAPH_CONFIG_KEY) or {}
        if not config.get("locked"):
            raise ValueError("请先确认并锁定图谱抽取配置")
        if not config.get("extractor_type"):
            raise ValueError("图谱抽取配置缺少 extractor_type")
        return config

    def _public_config(self, config: dict[str, Any]) -> dict[str, Any] | None:
        if not config:
            return None
        return {
            "locked": bool(config.get("locked")),
            "extractor_type": config.get("extractor_type"),
            "extractor_options": self._runtime_extractor_options(config),
            "created_at": config.get("created_at"),
            "created_by": config.get("created_by"),
            "updated_at": config.get("updated_at"),
            "updated_by": config.get("updated_by"),
        }

    @staticmethod
    def _project_build_job(latest_job: Any) -> tuple[str | None, int]:
        """把最近一次构建任务投影为前端状态语义；未知状态按无任务处理。"""
        if latest_job.status in {"pending", "running"}:
            return latest_job.status, round(latest_job.progress)
        if latest_job.status == "success":
            return "completed", 100
        if latest_job.status in {"failed", "cancelled"}:
            return "failed", 0
        return None, 0

    async def _filter_visible_subgraph(self, kb_id: str, result: dict[str, Any], *, session) -> dict[str, Any]:
        """Neo4j 尚未完成清理时，也不能发布 PG 已不可见的内容。"""
        chunk_ids = {n["properties"]["chunk_id"] for n in result["nodes"] if n["properties"].get("chunk_id")}
        chunk_ids.update(e["properties"]["chunk_id"] for e in result["edges"] if e["properties"].get("chunk_id"))
        chunk_ids.update(n["properties"]["source_chunk_id"] for n in result["nodes"] if n["properties"].get("source_chunk_id"))
        entity_ids = {n["properties"]["entity_id"] for n in result["nodes"] if n["properties"].get("entity_id")}
        visible_chunks, visible_entities = await self.graph_repo.visible_graph_ids(
            kb_id, list(chunk_ids), list(entity_ids), session=session
        )
        nodes = [
            n
            for n in result["nodes"]
            if (n["properties"].get("chunk_id") in visible_chunks or n["properties"].get("entity_id") in visible_entities)
        ]
        for node in nodes:
            properties = node["properties"]
            if properties.get("entity_id") and properties.get("source_chunk_id") not in visible_chunks:
                node["properties"] = {
                    key: properties[key] for key in ("entity_id", "normalized_name", "label", "kb_id") if key in properties
                }
                node["name"] = properties["normalized_name"]
                node["normalized"]["name"] = node["name"]
        node_ids = {n["id"] for n in nodes}
        edges = [
            e
            for e in result["edges"]
            if (e["source_id"] in node_ids and e["target_id"] in node_ids and e["properties"].get("chunk_id") in visible_chunks)
        ]
        return {"nodes": nodes, "edges": edges}

    @staticmethod
    def _build_where(exclude_chunk: bool, keyword: str) -> str:
        clauses = []
        if exclude_chunk:
            clauses.append("NOT n:Chunk")
        if keyword and keyword != "*":
            clauses.append(
                "(toLower(coalesce(n.name, '')) CONTAINS toLower($keyword)"
                " OR toLower(coalesce(n.content_preview, '')) CONTAINS toLower($keyword)"
                " OR toLower(coalesce(n.chunk_id, '')) CONTAINS toLower($keyword))"
            )
        return "WHERE " + " AND ".join(clauses) if clauses else ""

    def _build_query(self, label: str, keyword: str, max_depth: int, exclude_chunk: bool = False) -> str:
        where = self._build_where(exclude_chunk, keyword)

        if max_depth <= 0:
            return f"""
            MATCH (n:MilvusKB:`{label}`)
            {where}
            RETURN n AS h, null AS r, null AS t
            LIMIT $limit
            """

        path_node_filter = f"path_node:MilvusKB AND path_node:`{label}`"
        if exclude_chunk:
            path_node_filter += " AND NOT path_node:Chunk"

        return f"""
        MATCH (n:MilvusKB:`{label}`)
        {where}
        WITH n LIMIT $limit
        WITH collect(n) AS seeds
        UNWIND seeds AS seed
        OPTIONAL MATCH p = (seed)-[*1..{max_depth}]-(m:MilvusKB:`{label}`)
        WHERE all(path_node IN nodes(p) WHERE {path_node_filter})
        WITH seeds, p
        LIMIT $path_limit
        WITH seeds, collect(p) AS paths
        RETURN reduce(path_nodes = [], path IN paths | path_nodes + nodes(path)) + seeds AS nodes,
               reduce(path_edges = [], path IN paths | path_edges + relationships(path)) AS edges
        """

    def _process_query_result(self, result, limit: int, kb_id: str, exclude_chunk: bool = False) -> dict[str, Any]:
        nodes = []
        edges = []
        node_ids = set()
        edge_ids = set()

        for record in result:
            for key in ("h", "t"):
                raw_node = record.get(key)
                if raw_node is None:
                    continue
                node = self._normalize_node(raw_node, kb_id)
                if not node or node["id"] in node_ids:
                    continue
                if exclude_chunk and node.get("type") == "Chunk":
                    continue
                nodes.append(node)
                node_ids.add(node["id"])
            raw_edge = record.get("r")
            if raw_edge is not None:
                edge = self._normalize_edge(raw_edge)
                if edge and edge["id"] not in edge_ids:
                    edges.append(edge)
                    edge_ids.add(edge["id"])
            if len(nodes) >= limit:
                break

        return self._finalize_subgraph_result(nodes, edges, limit)

    def _process_subgraph_record(self, record: Any, limit: int, kb_id: str) -> dict[str, Any]:
        nodes = []
        edges = []
        node_ids = set()
        edge_ids = set()

        for raw_node in record.get("nodes") or []:
            node = self._normalize_node(raw_node, kb_id)
            if not node or node["id"] in node_ids:
                continue
            nodes.append(node)
            node_ids.add(node["id"])
            if len(nodes) >= limit:
                break

        for raw_edge in record.get("edges") or []:
            edge = self._normalize_edge(raw_edge)
            if not edge or edge["id"] in edge_ids:
                continue
            if edge["source_id"] not in node_ids or edge["target_id"] not in node_ids:
                continue
            edges.append(edge)
            edge_ids.add(edge["id"])

        return self._finalize_subgraph_result(nodes, edges, limit)

    @staticmethod
    def _finalize_subgraph_result(nodes: list[dict[str, Any]], edges: list[dict[str, Any]], limit: int) -> dict[str, Any]:
        limit = max(0, limit)
        final_nodes = nodes[:limit]
        node_ids = {node["id"] for node in final_nodes}
        final_edges = [edge for edge in edges if edge.get("source_id") in node_ids and edge.get("target_id") in node_ids]
        return {"nodes": final_nodes, "edges": final_edges[: KnowledgeGraphService._edge_limit(limit)]}

    @staticmethod
    def _edge_limit(node_limit: int) -> int:
        """图投影最多保留节点预算两倍的边。"""
        return max(0, node_limit) * 2

    def _normalize_node(self, raw_node: Any, kb_id: str | None = None) -> dict[str, Any]:
        if hasattr(raw_node, "element_id"):
            node_id = raw_node.element_id
            labels = list(raw_node.labels)
            properties = dict(raw_node.items())
        elif isinstance(raw_node, dict):
            node_id = raw_node.get("id") or raw_node.get("element_id")
            labels = raw_node.get("labels", [])
            properties = raw_node.get("properties") or {k: v for k, v in raw_node.items() if k not in {"id", "labels"}}
        else:
            return {}

        effective_kb_id = kb_id or self.kb_id
        kb_label = properties.get("kb_id") or effective_kb_id
        filtered_labels = [label for label in labels if label not in {"MilvusKB", kb_label}]
        entity_type = "Chunk" if "Chunk" in labels else properties.get("label", "Entity")
        name = properties.get("name") or properties.get("content_preview") or properties.get("chunk_id") or "Unknown"
        return {
            "id": node_id,
            "name": name,
            "original_id": node_id,
            "type": entity_type,
            "labels": filtered_labels,
            "properties": properties,
            "normalized": {
                "name": name,
                "type": entity_type,
                "source": "milvus",
            },
            "graph_type": "milvus",
        }

    def _normalize_edge(self, raw_edge: Any) -> dict[str, Any]:
        if hasattr(raw_edge, "element_id"):
            edge_id = raw_edge.element_id
            edge_type = raw_edge.type
            source_id = raw_edge.start_node.element_id
            target_id = raw_edge.end_node.element_id
            properties = dict(raw_edge.items())
            edge_type = properties.get("type") or edge_type
        elif isinstance(raw_edge, dict):
            edge_id = raw_edge.get("id")
            edge_type = raw_edge.get("type")
            source_id = raw_edge.get("source_id")
            target_id = raw_edge.get("target_id")
            properties = raw_edge.get("properties", {})
        else:
            return {}

        return {
            "id": edge_id,
            "source_id": source_id,
            "target_id": target_id,
            "type": edge_type,
            "properties": properties,
            "normalized": {
                "type": edge_type,
                "direction": "directed",
            },
        }
