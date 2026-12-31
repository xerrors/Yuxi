"""用独立库、桶和集合核对文档作业能否替换原有检索结果。"""

import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import create_async_engine

from test.integration.support.module_audit import serve_http
from test.integration.support.postgres_schema import isolated_schema, scoped_manager
from test.support.storage import object_metadata
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.knowledge import management
from yuxi.infrastructure.minio import get_minio_client, object_urls
from yuxi.infrastructure.neo4j import safe_neo4j_label
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.redis import close_async_redis_client
from yuxi.migrations.schema import create_business_tables, create_knowledge_tables
from yuxi.modules.background_jobs.dispatch import register_job_in_session
from yuxi.modules.background_jobs.models import BackgroundJobRecord, JobPermissionDenied
from yuxi.modules.background_jobs.repository import BackgroundJobRepository
from yuxi.modules.identity.models import User
from yuxi.modules.knowledge.cache import delete_cached_kb_config
from yuxi.modules.knowledge.graphs.extractors import GraphExtractorFactory, normalize_extraction_result
from yuxi.modules.knowledge.graphs.milvus_graph_vector_store import MilvusGraphVectorStore
from yuxi.modules.knowledge.graphs.service import KnowledgeGraphService
from yuxi.modules.knowledge.implementations import milvus
from yuxi.modules.knowledge.models import (
    KnowledgeBase,
    KnowledgeChunk,
    KnowledgeFile,
    KnowledgeGraphEntity,
    KnowledgeGraphEntityMention,
    KnowledgeImport,
    KnowledgeProjectionOutbox,
)
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.repositories.job_access import DocumentTask, require_current_manager
from yuxi.modules.knowledge.runtime import knowledge_base
from yuxi.modules.knowledge.services import document_actions, document_resets, documents, graph_build, imports, job_submission, uploads
from yuxi.modules.knowledge.services.projection_cleanup import process_knowledge_projections
from yuxi.modules.knowledge.storage import milvus as storage
from yuxi.modules.models.embed import select_embedding_model
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError, StateConflictError
from yuxi.workers.background_jobs import finalize_job_failure, process_background_job

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def library(monkeypatch):
    """固定向量和领取时机，作业、分块、写入、查询和清理均使用真实服务。"""
    async with isolated_schema("pytest_kb_docs") as (kb_id, _, postgres), AsyncExitStack() as cleanup:
        await create_knowledge_tables(postgres)
        await create_business_tables(postgres)
        monkeypatch.setattr(pg_manager, "get_async_session_context", postgres.get_async_session_context)
        monkeypatch.setattr(document_actions, "dispatch_job", AsyncMock())
        monkeypatch.setattr(job_submission, "dispatch_job", AsyncMock())
        monkeypatch.setattr(document_resets, "dispatch_job", AsyncMock())
        cleanup.push_async_callback(close_async_redis_client)
        cleanup.push_async_callback(delete_cached_kb_config, kb_id)

        client = get_minio_client()
        bucket = kb_id.replace("_", "-")
        monkeypatch.setattr(client, "KB_BUCKETS", dict.fromkeys(client.KB_BUCKETS, bucket))
        monkeypatch.setattr(object_urls, "_KNOWN_BUCKETS", object_urls._KNOWN_BUCKETS | {bucket})
        await asyncio.to_thread(client.ensure_bucket_exists, bucket)
        cleanup.push_async_callback(asyncio.to_thread, client.client.remove_bucket, bucket)
        cleanup.push_async_callback(client.adelete_objects_by_prefix, bucket, "")
        source = await client.aupload_file(bucket, f"{kb_id}/original/report/report.md", b"source")
        markdown = await client.aupload_file(bucket, f"{kb_id}/parsed/report/old/document.md", "项目周报".encode())

        info = SimpleNamespace(model_type="embedding", model_id="test", dimension=2)
        vectors = [[0.6, 0.8]]
        model = SimpleNamespace(batch_encode=lambda *_args, **_kwargs: vectors, abatch_encode=AsyncMock(return_value=vectors))
        monkeypatch.setattr(storage, "select_embedding_model", lambda _spec: model)
        monkeypatch.setattr(milvus.model_cache, "get_model_info", lambda _spec: info)
        monkeypatch.setattr(milvus.model_cache, "get_all_specs", lambda _kind: [])
        monkeypatch.setattr(milvus, "system_options", SimpleNamespace(get=AsyncMock(return_value={"embed_model": "test:embedding"})))
        executor = await knowledge_base.get_executor_for_type("milvus")

        async def drop_collection():
            executor.collections.pop(kb_id, None)
            if await asyncio.to_thread(milvus.utility.has_collection, kb_id, using=executor.connection_alias):
                await asyncio.to_thread(milvus.utility.drop_collection, kb_id, using=executor.connection_alias)

        cleanup.push_async_callback(drop_collection)
        kb = KnowledgeBase(
            kb_id=kb_id,
            name=kb_id,
            kb_type="milvus",
            embedding_model_spec="test:embedding",
            created_by="owner",
            share_config={
                "version": 2,
                "read_scope": {"access_level": "global"},
                "manage_scope": {"access_level": "user", "user_uids": ["editor"]},
            },
        )
        async with postgres.AsyncSession.begin() as session:
            session.add(kb)
            session.add(User(uid="editor", username="editor", role="admin", password_hash="fixture"))
            await session.flush()
            session.add(
                KnowledgeFile(
                    file_id="report", kb_id=kb_id, filename="report.md", path=source.url, markdown_file=markdown.url, status="parsed"
                )
            )
        yield kb, postgres.AsyncSession


async def index(kb, preset):
    """用指定规则提交入库，等待 worker 处理并读回用户可见结果。"""
    submission = await document_actions.submit_document_action(
        kb_info=kb, file_ids=["report"], params={"chunk_preset_id": preset}, operator_id="editor", action="index"
    )
    await process_background_job({}, submission["job_id"])
    job = await BackgroundJobRepository().get_by_id(submission["job_id"])
    return job.to_observation_dict()


async def assert_searchable(kb):
    """入库成功后的第一次检索就应命中当前分块。"""
    hits = await knowledge_base.aquery("周报", kb.kb_id)
    assert [(item["content"], item["metadata"]["generation"]) for item in hits] == [("项目周报", 2)]


async def test_incomplete_batch_retries_before_publication(library, monkeypatch):
    """第一批回执少写一条，末批可读也不能只发布后一批。"""
    kb, _ = library
    client = get_minio_client()
    content = "Q: 谁负责周报？\nA: 甲组\nQ: 谁负责汇总？\nA: 乙组"
    await client.aupload_file(client.KB_BUCKETS["parsed"], f"{kb.kb_id}/parsed/report/old/document.md", content.encode())
    monkeypatch.setattr(milvus, "MILVUS_CHUNK_EMBED_BATCH_SIZE", 1)
    upsert = milvus.Collection.upsert

    def miss_first_batch(*_args, **_kwargs):
        monkeypatch.setattr(milvus.Collection, "upsert", upsert)
        return SimpleNamespace(upsert_count=0)

    monkeypatch.setattr(milvus.Collection, "upsert", miss_first_batch)
    assert (await index(kb, "qa"))["status"] == "success"
    hits = await knowledge_base.aquery("周报", kb.kb_id)
    assert {hit["content"][-2:] for hit in hits} == {"甲组", "乙组"}


async def test_unreadable_vectors_do_not_replace_the_index(library, monkeypatch):
    """向量写入返回成功但新分块读不到，不能发布新版本或撤销原索引。"""
    kb, _ = library
    assert (await index(kb, "general"))["status"] == "success"
    original = await document_resets.read_markdown_for_edit(kb.kb_id, "report")
    collection = (await knowledge_base.get_executor_for_type("milvus")).collections[kb.kb_id]
    monkeypatch.setattr(collection, "upsert", Mock(return_value=SimpleNamespace(upsert_count=1)))
    assert (await index(kb, "general"))["status"] == "failed"
    assert (await KnowledgeFileRepository().get_by_file_id("report")).active_generation == 2
    await process_knowledge_projections()
    await assert_searchable(kb)
    assert await document_resets.read_markdown_for_edit(kb.kb_id, "report") == original


@pytest.mark.parametrize("rebuild", [False, True], ids=["first", "rebuild"])
async def test_no_qa_pairs_never_publish_an_empty_generation(library, rebuild):
    """单行周报没有问答对。首次入库和重新入库都提示检查规则，不清理活动版本。"""
    kb, sessions = library
    if rebuild:
        assert (await index(kb, "general"))["status"] == "success"
        await assert_searchable(kb)
        # 首次入库前没有旧分块，不需要向 Milvus 投递一次空清理。
        async with sessions() as session:
            assert not await session.scalar(select(KnowledgeProjectionOutbox))
    before = await KnowledgeFileRepository().get_by_file_id("report")
    job = await index(kb, "qa")
    assert job["status"] == "failed"
    assert "分块规则" in job["error"] and "分块规则" in job["result"]["items"][0]["error"]
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert file.status == "error_indexing" and "分块规则" in file.error_message
    assert file.active_generation == before.active_generation and file.building_generation is None
    assert (file.chunk_count, file.token_count, file.markdown_file) == (before.chunk_count, before.token_count, before.markdown_file)
    async with sessions() as session:
        assert not await session.scalar(select(KnowledgeProjectionOutbox))
    assert not await process_knowledge_projections()
    chunks = await KnowledgeChunkRepository().list_by_file_id("report")
    assert [chunk.content for chunk in chunks] == (["项目周报"] if rebuild else [])
    detail = await documents.get_file_info(kb.kb_id, "report")
    (listed,) = (await documents.list_document_files(kb.kb_id))["items"]
    assert detail["line_location"]["available"] is rebuild
    assert listed["has_active_chunks"] is detail["meta"]["has_active_chunks"] is rebuild
    if rebuild:
        await assert_searchable(kb)
    else:
        assert await knowledge_base.aquery("周报", kb.kb_id) == []


@pytest.mark.parametrize("reason", ["missing", "disabled"])
async def test_unavailable_embedding_before_reindex_keeps_file_and_processing_settings(library, monkeypatch, reason):
    """已有集合不能替代模型配置。未配置或停用模型时，保留文件状态、分块参数与索引。"""
    kb, sessions = library
    assert (await index(kb, "general"))["status"] == "success"
    await assert_searchable(kb)
    before = await KnowledgeFileRepository().get_by_file_id("report")
    if reason == "missing":
        async with sessions.begin() as session:
            (await session.scalar(select(KnowledgeBase))).embedding_model_spec = None
        await delete_cached_kb_config(kb.kb_id)
        job = await index(kb, "qa")
        assert "未配置 Embedding 模型" in job["error"]
        async with sessions.begin() as session:
            (await session.scalar(select(KnowledgeBase))).embedding_model_spec = kb.embedding_model_spec
        await delete_cached_kb_config(kb.kb_id)
    else:
        # 停用供应商后模型从缓存移除，知识库仍保存原来的模型标识。
        with monkeypatch.context() as disabled:
            disabled.setattr(storage, "select_embedding_model", select_embedding_model)
            disabled.setattr(milvus.model_cache, "get_model_info", lambda _spec: None)
            job = await index(kb, "qa")
    assert job["status"] == "failed"
    after = await KnowledgeFileRepository().get_by_file_id("report")
    assert after.status == before.status and after.processing_params == before.processing_params
    assert after.active_generation == before.active_generation and after.building_generation is None
    assert after.chunk_count == before.chunk_count and after.error_message == before.error_message
    assert (await documents.get_file_content(kb.kb_id, "report"))["line_location"]["available"]
    await assert_searchable(kb)


async def _claim_report(kb, action):
    """通过生产入口登记、领取作业，供中断和发布反例使用。"""
    submission = await document_actions.submit_document_action(
        kb_info=kb, file_ids=["report"], params={}, operator_id="editor", action=action
    )
    job_id = submission["job_id"]
    _, claimed = await BackgroundJobRepository().claim(job_id, worker_id="writer", lease_seconds=60)
    assert claimed
    return DocumentTask(kb_id=kb.kb_id, file_id="report", job_id=job_id, worker_id="writer")


async def test_empty_generation_cannot_displace_active_generation_at_commit(library):
    """即使调用方跳过分块校验，发布事务也不能切换版本或登记清理。"""
    kb, sessions = library
    files = KnowledgeFileRepository()
    task = await _claim_report(kb, "index")
    await files.claim_processing(task, action="index", additional_params={})
    generation = await files.begin_index_generation(task)
    with pytest.raises(ValueError, match="分块"):
        await files.finish_index_generation(task, generation=generation, chunk_count=0, token_count=0)
    assert (await files.get_by_file_id("report")).active_generation == 1
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeProjectionOutbox)) is None


@pytest_asyncio.fixture
async def indexed_document(library):
    """为文件的活动分块留下可核对的 PostgreSQL 提及和 Neo4j 关系。"""
    kb, sessions = library
    assert (await index(kb, "general"))["status"] == "success"
    await assert_searchable(kb)
    (chunk,) = await KnowledgeChunkRepository().list_by_file_id("report")
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeBase).values(graph_status="ready"))
        session.add(KnowledgeGraphEntity(kb_id=kb.kb_id, entity_id="project", name="项目", normalized_name="项目", label="project"))
        await session.flush()
        session.add(KnowledgeGraphEntityMention(kb_id=kb.kb_id, entity_id="project", chunk_id=chunk.chunk_id, file_id="report"))
    executor = await knowledge_base.get_executor_for_type("milvus")
    label = safe_neo4j_label(kb.kb_id)

    def graph(query):
        with executor.graph_service.driver.session() as connection:
            return connection.run(query, kb=kb.kb_id, chunk=chunk.chunk_id).data()

    try:
        await asyncio.to_thread(
            graph,
            f"CREATE (:Chunk:MilvusKB:`{label}` {{kb_id:$kb, file_id:'report', chunk_id:$chunk}})"
            f"-[:MENTIONS {{chunk_id:$chunk}}]->(:Entity:MilvusKB:`{label}` {{kb_id:$kb, entity_id:'project'}})",
        )
        yield kb, sessions, graph
    finally:
        await asyncio.to_thread(graph, f"MATCH (n:MilvusKB:`{label}` {{kb_id:$kb}}) DETACH DELETE n")


async def submit_edit(kb):
    """读取当前修订，提交正文后让测试选择领取时机。"""
    revision = (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["revision"]
    job = await document_resets.submit_document_reset(
        kb.kb_id, "report", operator_id="editor", action="save_markdown", content="新正文", expected_revision=revision
    )
    return job["job_id"]


async def revoke(sessions, *, delete=False):
    """使用独立事务撤销管理权或注销提交账号。"""
    async with sessions.begin() as session:
        if delete:
            (await session.scalar(select(User).where(User.uid == "editor"))).is_deleted = 1
        else:
            kb = await session.scalar(select(KnowledgeBase))
            kb.share_config = {**kb.share_config, "manage_scope": None}


async def wait_for_lock(gate, worker):
    """等 PostgreSQL 确认当前连接阻塞了 worker，排除任务尚未开始的情况。"""
    waiting = text("SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))")
    while not await gate.scalar(waiting):
        assert not worker.done()
        await asyncio.sleep(0.02)


async def expire_job(sessions, job_id):
    """让真实租约过期，走正式的失联回收和失败回调。"""
    async with sessions.begin() as admin:
        await admin.execute(
            update(BackgroundJobRecord).where(BackgroundJobRecord.id == job_id).values(lease_expires_at=utc_now() - timedelta(seconds=1))
        )
    await BackgroundJobRepository().reconcile_expired_leases(before_fail=finalize_job_failure)


@pytest_asyncio.fixture
async def editor_http(library):
    """请求走真实路由和权限依赖，登录账号由测试提供。"""
    app = FastAPI()
    app.include_router(management.knowledge)
    app.add_exception_handler(DomainError, domain_error_handler)
    app.dependency_overrides[management.get_admin_user] = lambda: SimpleNamespace(uid="editor", role="admin")
    async with serve_http(app) as client:
        yield client


async def test_concurrent_submissions_exclude_other_writes_and_reuse_pending_jobs(library, editor_http):
    """两个提交抢同一个库，只有一个能登记。相同的全量任务可重用，读取和取消不受影响。"""
    kb, sessions = library
    base = f"/knowledge/knowledge-bases/{kb.kb_id}"
    docs = f"{base}/documents"
    left, right = await asyncio.gather(
        editor_http.post(f"{docs}/index", json={"file_ids": ["report"]}),
        editor_http.post(f"{docs}/report/reparse", json={"params": {}}),
    )
    assert sorted([left.status_code, right.status_code]) == [200, 409]
    async with sessions() as session:
        job = (await session.scalars(select(BackgroundJobRecord))).one()
    assert (await editor_http.get(f"{docs}/report/markdown")).status_code == 200
    assert (await editor_http.delete(base)).status_code == 409
    await BackgroundJobRepository().request_cancel(job.id)
    await process_background_job({}, job.id)
    assert (await BackgroundJobRepository().get_by_id(job.id)).status == "cancelled"

    same = await asyncio.gather(*(editor_http.post(f"{docs}/index-pending") for _ in range(2)))
    assert all(response.status_code == 200 for response in same)
    assert len({response.json()["job_id"] for response in same}) == 1

    # 最后一份文档被领取后，待办计数为零，原任务仍在执行。
    job_id = same[0].json()["job_id"]
    _, claimed = await BackgroundJobRepository().claim(job_id, worker_id="writer", lease_seconds=60)
    assert claimed
    task = DocumentTask(kb_id=kb.kb_id, file_id="report", job_id=job_id, worker_id="writer")
    await KnowledgeFileRepository().claim_processing(task, action="index", additional_params={})
    repeated = await editor_http.post(f"{docs}/index-pending")
    assert repeated.status_code == 200
    assert repeated.json()["job_id"] == job_id
    assert repeated.json()["queued_count"] == 1
    different = await editor_http.post(f"{docs}/index-pending", json={"params": {"chunk_preset_id": "general"}})
    assert different.status_code == 409
    # 有效的第二名管理员也不能复用别人的待办作业。
    async with sessions.begin() as session:
        session.add(User(uid="owner", username="owner", role="admin", password_hash="fixture"))
    with pytest.raises(StateConflictError):
        await document_actions.submit_pending_document_action(kb_info=kb, params={}, operator_id="owner", action="index")
    assert (await editor_http.post(f"{docs}/parse-pending")).status_code == 409
    await BackgroundJobRepository().request_cancel(job_id)
    assert (await editor_http.post(f"{docs}/index-pending")).status_code == 409


async def test_long_filename_only_shortens_job_title(library, editor_http):
    """操作标题超长不能阻断重新解析、编辑和清图，也不能改动原文件。"""
    kb, sessions = library
    name = "周" * 246 + ".md"
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeFile).values(filename=name))
    base = f"/knowledge/knowledge-bases/{kb.kb_id}"
    doc = f"{base}/documents/report"
    for path in (f"{doc}/reparse", f"{doc}/markdown", f"{base}/graph-build/files/report/clear"):
        body = {}
        if path.endswith("/markdown"):
            revision = (await editor_http.get(path)).json()["revision"]
            body = {"content": "新版周报", "expected_revision": revision}
        result = await editor_http.post(path, json=body)
        assert result.status_code == 200
        job_id = result.json()["job_id"]
        await process_background_job({}, job_id)
        job = await BackgroundJobRepository().get_by_id(job_id)
        assert job.status == "success" and job.payload["file_id"] == "report"
        assert len(job.name) <= 255 and "周" in job.name
    assert (await KnowledgeFileRepository().get_by_file_id("report")).filename == name
    assert (await editor_http.get(f"{doc}/markdown")).json()["content"] == "新版周报"
    client = get_minio_client()
    assert await client.adownload_file(client.KB_BUCKETS["documents"], f"{kb.kb_id}/original/report/report.md") == b"source"


async def test_expired_legacy_reparse_releases_file(library):
    """旧版 worker 在重新解析中失联，升级后仍可再次提交。"""
    kb, sessions = library
    request = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action="reparse")
    job_id = request["job_id"]
    async with sessions.begin() as session:
        await session.execute(update(BackgroundJobRecord).values(status="running", worker_id="old"))
        await session.execute(update(KnowledgeFile).values(status="parsing", processing_owner="old", processing_job_id=job_id))
    await expire_job(sessions, job_id)
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert (file.status, file.processing_owner, file.processing_job_id) == ("error_parsing", None, None)
    retry = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action="reparse")
    assert retry["job_id"] != job_id


async def _delete_report(client, kb_id):
    target = dict(file_id="report", filename="report.md", parent_id=None, is_folder=False)
    response = await client.request("DELETE", f"/knowledge/knowledge-bases/{kb_id}/documents/batch", json={"targets": [target]})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("action", ["clear_index", "index", "delete", "legacy_parse", "missing_body"])
async def test_actual_chunks_determine_graph_invalidation(indexed_document, editor_http, action):
    """旧库中分块统计缺失，撤销实际索引时仍须暂停图谱并回收分块。"""
    kb, sessions, _ = indexed_document
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeFile).values(chunk_count=0))
    if action == "delete":
        await _delete_report(editor_http, kb.kb_id)
    elif action in {"legacy_parse", "missing_body"}:
        # 旧版可能丢了正文指针，或保留了没有版本号的路径。两者都不能跳过索引撤销。
        client = get_minio_client()
        bucket = client.KB_BUCKETS["parsed"]
        old = await client.aupload_file(bucket, f"{kb.kb_id}/parsed/report/content.md", b"legacy")
        async with sessions.begin() as session:
            await session.execute(
                update(KnowledgeFile).values(status="uploaded", markdown_file=old.url if action == "legacy_parse" else None)
            )
        job = await document_actions.submit_document_action(
            kb_info=kb, file_ids=["report"], params={}, operator_id="editor", action="parse"
        )
        await process_background_job({}, job["job_id"])
        assert (await BackgroundJobRepository().get_by_id(job["job_id"])).status == "success"
        assert await knowledge_base.aquery("周报", kb.kb_id) == []
        assert await client.adownload_file(bucket, f"{kb.kb_id}/parsed/report/content.md") == b"legacy"
    elif action == "index":
        assert (await index(kb, "general"))["status"] == "success"
    else:
        job = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action=action)
        await process_background_job({}, job["job_id"])
        assert (await BackgroundJobRepository().get_by_id(job["job_id"])).status == "success"
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "stale"
    await process_knowledge_projections()
    async with sessions() as session:
        assert not await session.scalar(select(KnowledgeChunk).where(KnowledgeChunk.generation == 2))


@pytest.mark.parametrize("action", ["parse", "index"])
async def test_cancel_before_publication_does_not_activate_inflight_writes(library, monkeypatch, action):
    """外部存储返回前已收到取消，不能发布新正文或索引。"""
    kb, sessions = library
    jobs = BackgroundJobRepository()
    if action == "parse":
        async with sessions.begin() as session:
            await session.execute(update(KnowledgeFile).values(status="uploaded", markdown_file=None))
    else:
        assert (await index(kb, "general"))["status"] == "success"
    before = await KnowledgeFileRepository().get_by_file_id("report")
    submission = await document_actions.submit_document_action(
        kb_info=kb, file_ids=["report"], params={"chunk_preset_id": "general"}, operator_id="editor", action=action
    )
    job_id = submission["job_id"]
    if action == "parse":
        client = get_minio_client()
        upload = client.aupload_file

        async def cancel_upload(**kwargs):
            result = await upload(**kwargs)
            await jobs.request_cancel(job_id)
            return result

        monkeypatch.setattr(client, "aupload_file", cancel_upload)
    else:
        model = storage.select_embedding_model("test:embedding")

        async def cancel_embedding(*_args, **_kwargs):
            await jobs.request_cancel(job_id)
            return [[0.6, 0.8]]

        monkeypatch.setattr(model, "abatch_encode", cancel_embedding)

    await process_background_job({}, job_id)
    assert (await jobs.get_by_id(job_id)).status == "cancelled"
    after = await KnowledgeFileRepository().get_by_file_id("report")
    assert after.markdown_file == before.markdown_file and after.active_generation == before.active_generation
    assert after.processing_job_id is None and after.building_generation is None
    if action == "index":
        await process_knowledge_projections()
        await assert_searchable(kb)


@pytest.mark.parametrize("action", ["reparse", "clear_parse", "clear_index"])
async def test_switch_content_retires_only_superseded_versions(indexed_document, editor_http, monkeypatch, action):
    """回收器运行前就拒绝旧图。重新解析保留原件，清除入库仍能看正文和图片。"""
    from yuxi.modules.documents import service as parsing

    kb, sessions, _ = indexed_document
    client = get_minio_client()
    bucket = client.KB_BUCKETS["parsed"]
    prefix = f"{kb.kb_id}/kb-images/report/"
    await client.aupload_file(bucket, prefix + "old/photo.png", b"old")
    path = f"/knowledge/knowledge-bases/{kb.kb_id}/images/kb-images/report/"

    async def parse(*, image_prefix, image_bucket, **kwargs):
        await client.aupload_file(image_bucket, image_prefix + "photo.png", b"new")
        return "新解析正文"

    monkeypatch.setattr(parsing, "parse_to_hosted_markdown", parse)
    assert (await editor_http.get(path + "old/photo.png")).content == b"old"
    submitted = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action=action)
    await process_background_job({}, submitted["job_id"])
    job = await BackgroundJobRepository().get_by_id(submitted["job_id"])
    assert job.status == "success"
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert file.active_generation == 3 and file.chunk_count == 0 and file.token_count == 0
    assert file.status == ("uploaded" if action == "clear_parse" else "parsed")
    # 任务只公开已落库的状态，不包含正文、存储路径或回收信息。
    assert job.result == {
        "kb_id": kb.kb_id,
        "items": [{"file_id": file.file_id, "status": file.status}],
        "processed": 1,
        "succeeded": 1,
        "failed": 0,
    }
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "stale"
    assert not await KnowledgeChunkRepository().list_by_file_id("report")
    assert (await editor_http.get(path + "old/photo.png")).status_code == (200 if action == "clear_index" else 404)
    assert await client.astat_file(bucket, prefix + "old/photo.png")
    await process_knowledge_projections()
    assert bool(await client.astat_file(bucket, prefix + "old/photo.png")) == (action == "clear_index")
    assert await client.adownload_file(bucket, f"{kb.kb_id}/original/report/report.md") == b"source"
    if action == "reparse":
        assert (await editor_http.get(path + file.image_attempt + "/photo.png")).content == b"new"
        assert await documents.read_markdown_from_minio(file.markdown_file) == "新解析正文"
    elif action == "clear_parse":
        assert not file.markdown_file and not file.image_attempt
    else:
        assert await documents.read_markdown_from_minio(file.markdown_file) == "项目周报"


async def test_retry_during_import_precheck_reuses_job(library, monkeypatch):
    """同一导入在读回执和检查活动作业之间重试，两个请求均应拿到原作业。"""
    kb, sessions = library
    client = get_minio_client()
    monkeypatch.setattr(type(client), "KB_BUCKETS", client.KB_BUCKETS)
    monkeypatch.setattr(imports, "dispatch_job", AsyncMock())
    staged = await uploads.stage_document(kb_id=kb.kb_id, filename="retry.txt", content=b"retry")
    request = dict(
        kb_id=kb.kb_id,
        operator_id="editor",
        items=[staged.upload.url],
        params={"content_hashes": {staged.upload.url: staged.content_hash}},
        process=True,
        import_id="same",
    )
    check_idle = imports.require_idle_library
    replay = None

    async def concurrent_retry(session, kb_id):
        nonlocal replay
        if replay is None:
            replay = asyncio.create_task(imports.register_import(**request))
            await wait_for_lock(session, replay)
        await check_idle(session, kb_id)

    monkeypatch.setattr(imports, "require_idle_library", concurrent_retry)
    async with asyncio.timeout(10):
        first = await imports.register_import(**request)
        assert await replay == first
    async with sessions() as session:
        assert (await session.scalars(select(BackgroundJobRecord.id))).one() == first["job_id"]


@pytest.mark.parametrize("path", ["documents/add", "documents"])
async def test_upload_losing_management_before_registration_keeps_only_staging(library, editor_http, monkeypatch, path):
    """暂存原件转存期间撤权，两种导入入口都应拒绝登记，回收本批副本。"""
    kb, sessions = library
    client = get_minio_client()
    monkeypatch.setattr(type(client), "KB_BUCKETS", client.KB_BUCKETS)
    monkeypatch.setattr(imports, "dispatch_job", AsyncMock())
    staged = await uploads.stage_document(kb_id=kb.kb_id, filename="周报.txt", content=b"weekly")
    item = staged.upload.url
    before = await object_metadata(client, staged.upload.bucket_name)
    upload = client.aupload_file

    async def upload_then_revoke(**kwargs):
        result = await upload(**kwargs)
        await revoke(sessions)
        return result

    monkeypatch.setattr(client, "aupload_file", upload_then_revoke)
    response = await editor_http.post(
        f"/knowledge/knowledge-bases/{kb.kb_id}/{path}",
        json={"items": [item], "params": {"content_hashes": {item: staged.content_hash}}},
    )
    assert response.status_code == 403 and "管理权" in response.text
    async with sessions() as session:
        assert list(await session.scalars(select(KnowledgeFile.file_id))) == ["report"]
        assert await session.scalar(select(KnowledgeImport)) is None
        assert await session.scalar(select(BackgroundJobRecord)) is None
    assert await object_metadata(client, staged.upload.bucket_name) == before
    imports.dispatch_job.assert_not_awaited()


@pytest.mark.parametrize("change", ["waiting", "embedding", "retry", "after_upsert", "expired"])
async def test_index_requires_current_manager_before_claim_and_publication(indexed_document, monkeypatch, change):
    """排队或生成向量时撤权，不能替换活动版本、删除旧分块和图谱。"""
    kb, sessions, graph = indexed_document
    submitted = await document_actions.submit_document_action(
        kb_info=kb, file_ids=["report"], params={"chunk_preset_id": "general"}, operator_id="editor", action="index"
    )
    collection = (await knowledge_base.get_executor_for_type("milvus")).collections[kb.kb_id]
    if change == "waiting":
        await revoke(sessions)
    elif change == "embedding":
        model = storage.select_embedding_model("test:embedding")

        async def revoke_before_returning_vectors(*_args, **_kwargs):
            await revoke(sessions)
            return [[0.6, 0.8]]

        monkeypatch.setattr(model, "abatch_encode", revoke_before_returning_vectors)
    else:
        upsert = collection.upsert
        loop = asyncio.get_running_loop()

        def upsert_then_revoke(*args, **kwargs):
            if change == "retry":
                monkeypatch.setattr(collection, "upsert", upsert)
                asyncio.run_coroutine_threadsafe(revoke(sessions), loop).result(timeout=5)
                raise ConnectionError("first upsert failed")
            result = upsert(*args, **kwargs)
            interrupt = expire_job(sessions, submitted["job_id"]) if change == "expired" else revoke(sessions)
            asyncio.run_coroutine_threadsafe(interrupt, loop).result(timeout=5)
            return result

        monkeypatch.setattr(collection, "upsert", upsert_then_revoke)
    await process_background_job({}, submitted["job_id"])
    job = await BackgroundJobRepository().get_by_id(submitted["job_id"])
    if change == "retry":
        assert not await asyncio.to_thread(
            collection.query, expr="generation == 3", output_fields=["generation"], consistency_level="Strong"
        )
    with monkeypatch.context() as lag:
        if change == "after_upsert":
            # 默认一致性的读取可以晚于刚完成的写入，不能据此把回收事件标为成功。
            query = collection.query

            def stale_read(*args, **kwargs):
                return query(*args, **kwargs) if kwargs.get("consistency_level") == "Strong" else []

            lag.setattr(collection, "query", stale_read)
        await process_knowledge_projections()
    assert job.status == "failed"
    if change != "expired":
        assert "管理权" in job.to_observation_dict()["error"]
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert file.status == ("indexed" if change == "waiting" else "error_indexing")
    assert (file.active_generation, file.chunk_count, file.building_generation, file.processing_job_id) == (2, 1, None, None)
    async with sessions() as session:
        assert (await session.scalar(select(KnowledgeGraphEntityMention))).entity_id == "project"
        assert list(await session.scalars(select(KnowledgeChunk.generation))) == [2]
    rows = await asyncio.to_thread(collection.query, expr='file_id == "report"', output_fields=["generation"], consistency_level="Strong")
    assert [row["generation"] for row in rows] == [2]
    assert await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb})-[:MENTIONS]->(e) RETURN e.entity_id") == [{"e.entity_id": "project"}]
    await assert_searchable(kb)


@pytest.mark.parametrize("action", ["parse", "pending", "ingest", "legacy_ingest", "missing_user"])
async def test_processing_requires_the_original_submitter(library, action):
    """普通解析、待处理文件和新旧导入作业均须找到仍有管理权的原提交人。"""
    kb, sessions = library
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeFile).values(status="uploaded", markdown_file=None))
    if action in {"parse", "pending"}:
        options = {"kb_info": kb, "params": {}, "operator_id": "editor", "action": "parse"}
        if action == "parse":
            result = await document_actions.submit_document_action(file_ids=["report"], **options)
        else:
            result = await document_actions.submit_pending_document_action(**options)
        job_id = result["job_id"]
    else:
        payload = {"kb_id": kb.kb_id, "params": {"auto_index": True, "chunk_preset_id": "general"}}
        if action != "missing_user":
            payload["operator_id"] = "editor"
        if action == "legacy_ingest":
            payload["files"] = [{"file_id": "report"}]
        else:
            payload["file_ids"] = ["report"]
        async with sessions.begin() as session:
            registered, _ = await register_job_in_session(session, name="导入", job_type="knowledge_ingest", payload=payload)
        job_id = registered.id
    if action != "missing_user":
        await revoke(sessions, delete=True)
    client = get_minio_client()
    bucket = client.KB_BUCKETS["parsed"]
    before = await object_metadata(client, bucket)
    await process_background_job({}, job_id)
    job = await BackgroundJobRepository().get_by_id(job_id)
    assert job.status == "failed" and "账号" in job.to_observation_dict()["error"]
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert (file.status, file.markdown_file, file.processing_job_id, file.updated_by) == ("uploaded", None, None, None)
    assert await object_metadata(client, bucket) == before


@pytest.mark.parametrize("step", ["legacy_success", "parse", "auto_index"])
async def test_automatic_ingest_rechecks_management_between_steps(library, monkeypatch, step):
    """旧的导入作业仍能正常解析、入库。中途撤权只拦截未完成的阶段。"""
    kb, sessions = library
    client = get_minio_client()
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeFile).values(status="uploaded", markdown_file=None))
        payload = {
            "kb_id": kb.kb_id,
            "operator_id": "editor",
            "files": [{"file_id": "report"}],
            "params": {"auto_index": True, "chunk_preset_id": "general"},
        }
        job, _ = await register_job_in_session(session, name="旧版导入", job_type="knowledge_ingest", payload=payload)
    original_upload = client.aupload_file
    bucket = client.KB_BUCKETS["parsed"]
    before = await object_metadata(client, bucket)
    if step == "parse":

        async def upload_then_revoke(**kwargs):
            uploaded = await original_upload(**kwargs)
            await revoke(sessions)
            return uploaded

        monkeypatch.setattr(client, "aupload_file", upload_then_revoke)
    elif step == "auto_index":

        async def embed_then_revoke(*_args, **_kwargs):
            await revoke(sessions)
            return [[0.6, 0.8]]

        monkeypatch.setattr(storage.select_embedding_model("test:embedding"), "abatch_encode", embed_then_revoke)
    await process_background_job({}, job.id)
    result = (await BackgroundJobRepository().get_by_id(job.id)).to_observation_dict()
    file = await KnowledgeFileRepository().get_by_file_id("report")
    if step == "legacy_success":
        assert result["status"] == "success" and file.status == "indexed" and file.chunk_count == 1
    else:
        assert result["status"] == "failed" and "管理权" in result["error"]
        assert file.processing_job_id is None and file.chunk_count == 0
        if step == "parse":
            assert file.status == "error_parsing" and file.markdown_file is None
            assert await object_metadata(client, bucket) == before
        else:
            assert file.status == "error_indexing" and file.markdown_file


@pytest.mark.parametrize("change", ["none", "revoke", "delete", "after_upload"])
async def test_save_markdown_requires_current_manager(indexed_document, monkeypatch, change):
    """任务排队或正文暂存期间撤权，原稿、索引、图谱和原件均须保留。"""
    kb, sessions, graph = indexed_document
    client = get_minio_client()
    bucket = client.KB_BUCKETS["parsed"]
    objects = await object_metadata(client, bucket)
    before = await KnowledgeFileRepository().get_by_file_id("report")
    job_id = await submit_edit(kb)
    assert (await BackgroundJobRepository().get_by_id(job_id)).status == "pending"
    if change in {"revoke", "delete"}:
        await revoke(sessions, delete=change == "delete")
    elif change == "after_upload":
        upload = client.aupload_file

        async def upload_then_revoke(**kwargs):
            result = await upload(**kwargs)
            await revoke(sessions)
            return result

        monkeypatch.setattr(client, "aupload_file", upload_then_revoke)

    await process_background_job({}, job_id)
    record = await BackgroundJobRepository().get_by_id(job_id)
    assert "content" not in record.payload
    job = record.to_observation_dict()
    file = await KnowledgeFileRepository().get_by_file_id("report")
    content = (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"]
    assert await client.adownload_file(bucket, f"{kb.kb_id}/original/report/report.md") == b"source"
    async with sessions() as session:
        mention = await session.scalar(select(KnowledgeGraphEntityMention))
    links = await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb})-[:MENTIONS]->(e) RETURN e.entity_id AS entity")
    if change == "none":
        assert job["status"] == "success" and content == "新正文"
        assert file.status == "parsed" and file.chunk_count == 0 and file.updated_by == "editor"
        assert mention and links
        async with sessions() as session:
            assert await session.scalar(select(KnowledgeBase.graph_status)) == "stale"
        assert await knowledge_base.aquery("周报", kb.kb_id) == []
        await process_knowledge_projections()
        assert not await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb}) RETURN n")
        assert len(await object_metadata(client, bucket)) == 2
    else:
        assert job["status"] == "failed"
        assert ("账号" if change == "delete" else "管理权") in job["error"]
        assert content == "项目周报"
        assert (file.status, file.generation, file.active_generation, file.chunk_count) == ("indexed", 2, 2, 1)
        assert (file.markdown_file, file.updated_by, file.processing_job_id) == (before.markdown_file, before.updated_by, None)
        assert await object_metadata(client, bucket) == objects
        assert mention.entity_id == "project" and links == [{"entity": "project"}]
        await assert_searchable(kb)


@pytest.mark.parametrize("change", ["none", "delete", "legacy"])
async def test_graph_clear_requires_the_authenticated_submitter(indexed_document, editor_http, change):
    """路由只记录登录账号。已注销或无法识别提交人的旧作业必须保留图谱。"""
    kb, sessions, graph = indexed_document
    path = f"/knowledge/knowledge-bases/{kb.kb_id}/graph-build/files/report/clear"
    response = await editor_http.post(path, json={"operator_id": "owner"})
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    if change == "delete":
        await revoke(sessions, delete=True)
    elif change == "legacy":
        async with sessions.begin() as session:
            job = await session.get(BackgroundJobRecord, job_id)
            job.payload = {key: value for key, value in job.payload.items() if key != "operator_id"}
    await process_background_job({}, job_id)
    job = await BackgroundJobRepository().get_by_id(job_id)
    async with sessions() as session:
        mention = await session.scalar(select(KnowledgeGraphEntityMention))
    links = await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb})-[:MENTIONS]->(e) RETURN e.entity_id AS entity")
    if change == "none":
        assert job.status == "success" and job.payload["operator_id"] == "editor"
        assert mention and links
        async with sessions() as session:
            assert await session.scalar(select(KnowledgeBase.graph_status)) == "stale"
        await process_knowledge_projections()
        async with sessions() as session:
            assert await session.scalar(select(KnowledgeGraphEntityMention)) is None
        assert not await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb}) RETURN n")
    else:
        assert job.status == "failed" and "账号" in job.to_observation_dict()["error"]
        assert mention.entity_id == "project" and links == [{"entity": "project"}]
    await assert_searchable(kb)


@pytest.mark.parametrize("action", ["index", "reconcile"])
async def test_revoked_graph_job_must_not_update_chunk_state(library, editor_http, action):
    """构建与修复共用图谱作业入口，撤权后不能重置分块的图谱状态。"""
    kb, sessions = library
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeBase).values(additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}})
        )
        session.add(
            KnowledgeChunk(
                chunk_id="old",
                kb_id=kb.kb_id,
                file_id="report",
                chunk_index=0,
                content="正文",
                graph_structure_indexed=True,
                graph_indexed=True,
            )
        )
    path = f"/knowledge/knowledge-bases/{kb.kb_id}/graph-build/{action}"
    response = await editor_http.post(path, json={"mode": "all_vectors"} if action == "reconcile" else {})
    assert response.status_code == 200
    await revoke(sessions)
    assert (await editor_http.post(path)).status_code == 403
    job_id = response.json()["job_id"]
    await process_background_job({}, job_id)
    job = await BackgroundJobRepository().get_by_id(job_id)
    assert job.status == "failed" and "管理权" in job.to_observation_dict()["error"]
    assert job.payload["operator_id"] == "editor"
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeChunk.graph_indexed))


@pytest.mark.parametrize("target", ["account", "grant"])
async def test_graph_write_reloads_management_in_existing_session(library, target):
    """持有旧账号和库对象的写事务必须识别其他事务刚提交的降权。"""
    kb, sessions = library
    async with sessions.begin() as writer:
        account = await writer.scalar(select(User))
        current = await writer.scalar(select(KnowledgeBase))
        await require_current_manager(writer, kb.kb_id, account.uid)
        async with sessions.begin() as admin:
            if target == "account":
                await admin.execute(update(User).values(role="user"))
            else:
                await admin.execute(update(KnowledgeBase).values(share_config={**current.share_config, "manage_scope": None}))
        with pytest.raises(JobPermissionDenied, match="管理权"):
            await require_current_manager(writer, kb.kb_id, account.uid)


async def test_graph_writes_reuse_connection_when_pool_is_full(library, monkeypatch):
    """投影锁和图谱写入各占一条连接，事务复查不可等待第三条连接。"""
    kb, sessions = library
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeBase).values(additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}})
        )
        session.add(KnowledgeChunk(chunk_id="old", kb_id=kb.kb_id, file_id="report", chunk_index=0, content="正文"))

    extracted = {"entities": [{"text": "进展"}], "relations": []}
    extractor = SimpleNamespace(extractor_type="llm", extract=AsyncMock(return_value=extracted))
    monkeypatch.setattr(GraphExtractorFactory, "create", lambda *_: extractor)
    monkeypatch.setattr("yuxi.modules.knowledge.graphs.service.GRAPH_EXTRACTION_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(
        KnowledgeGraphService,
        "write_chunk_graph",
        lambda service, kb_id, _, result: (service._build_entity_records(kb_id, result["entities"]), []),
    )
    store = SimpleNamespace(upsert_graph_records=AsyncMock())
    monkeypatch.setattr(KnowledgeGraphService, "get_graph_vector_store", AsyncMock(return_value=store))
    job = await graph_build.start_graph_build(kb.kb_id, operator_id="editor")
    engine = create_async_engine(
        sessions.kw["bind"].url,
        connect_args={"server_settings": {"search_path": kb.kb_id}},
        pool_size=2,
        max_overflow=0,
        pool_timeout=1,
    )
    try:
        with monkeypatch.context() as limited:
            limited.setattr(pg_manager, "get_async_session_context", scoped_manager(engine).get_async_session_context)
            async with asyncio.timeout(10):
                await process_background_job({}, job.id)
    finally:
        await engine.dispose()
    assert (await BackgroundJobRepository().get_by_id(job.id)).status == "success"
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeChunk.graph_indexed))
        assert await session.scalar(select(KnowledgeGraphEntity.vector_status)) == "indexed"


@pytest.mark.parametrize("step", ["model", "success", "failure", "retry"])
async def test_graph_extraction_cannot_publish_after_revocation(library, monkeypatch, step):
    """等待模型或分块行锁期间撤权，抽取结果、失败信息和重试次数都不应改动。"""
    kb, sessions = library
    details = {"status": "failed", "attempt_count": 3} if step == "retry" else {"status": "pending", "attempt_count": 0}
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeBase).values(additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}})
        )
        session.add(
            KnowledgeChunk(
                chunk_id="old", kb_id=kb.kb_id, file_id="report", chunk_index=0, content="正文", graph_extraction_details=details
            )
        )

    async def extract(_content):
        if step == "model":
            await revoke(sessions)
        if step == "failure":
            raise RuntimeError("模型不可用")
        return {"entities": [], "relations": []}

    monkeypatch.setattr("yuxi.modules.knowledge.graphs.service.GRAPH_EXTRACTION_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(GraphExtractorFactory, "create", lambda *_: SimpleNamespace(extractor_type="llm", extract=extract))
    job = await graph_build.start_graph_build(kb.kb_id, operator_id="editor")
    async with asyncio.timeout(10), sessions() as gate, asyncio.TaskGroup() as tasks:
        if step == "model":
            await process_background_job({}, job.id)
        else:
            await gate.scalar(select(KnowledgeChunk).with_for_update())
            worker = tasks.create_task(process_background_job({}, job.id))
            await wait_for_lock(gate, worker)
            await revoke(sessions)
            await gate.rollback()
    async with sessions() as session:
        chunk = await session.scalar(select(KnowledgeChunk))
        assert chunk.extraction_result is None and not chunk.graph_structure_indexed and not chunk.graph_indexed
        assert chunk.graph_extraction_details == details
    result = (await BackgroundJobRepository().get_by_id(job.id)).to_observation_dict()
    assert result["status"] == "failed" and "管理权" in result["error"]


@pytest.mark.parametrize("step", ["vector", "after_batch", "final"])
async def test_graph_vectors_recheck_management_after_waiting_for_rows(library, monkeypatch, step):
    """等待向量或分块行锁期间撤权。已提交的向量保留，未发布的向量释放领取标记。"""
    kb, sessions = library
    initial = "indexed" if step == "final" else "pending"
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeBase).values(additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}})
        )
        session.add(
            KnowledgeChunk(chunk_id="old", kb_id=kb.kb_id, file_id="report", chunk_index=0, content="正文", graph_structure_indexed=True)
        )
        session.add(
            KnowledgeGraphEntity(
                kb_id=kb.kb_id, entity_id="project", name="项目", normalized_name="项目", label="project", vector_status=initial
            )
        )
        await session.flush()
        session.add(KnowledgeGraphEntityMention(kb_id=kb.kb_id, entity_id="project", chunk_id="old", file_id="report"))
    monkeypatch.setattr(GraphExtractorFactory, "create", lambda *_: SimpleNamespace(extractor_type="llm"))
    job = await graph_build.start_graph_build(kb.kb_id, operator_id="editor")
    async with asyncio.timeout(10), sessions() as gate, asyncio.TaskGroup() as tasks:
        claimed = asyncio.Event()

        async def upsert_graph_records(**_kwargs):
            if step == "vector":
                # 认领使用 SKIP LOCKED，须等认领提交后再拦住完成标记。
                await gate.scalar(select(KnowledgeGraphEntity).with_for_update())
                claimed.set()

        store = SimpleNamespace(upsert_graph_records=upsert_graph_records)
        monkeypatch.setattr(KnowledgeGraphService, "get_graph_vector_store", AsyncMock(return_value=store))
        if step != "vector":
            await gate.scalar(select(KnowledgeChunk).with_for_update())
        worker = tasks.create_task(process_background_job({}, job.id))
        if step == "vector":
            await claimed.wait()
        await wait_for_lock(gate, worker)
        await revoke(sessions)
        await gate.rollback()
    async with sessions() as session:
        entity = await session.scalar(select(KnowledgeGraphEntity))
        assert entity.vector_status == ("indexed" if step == "after_batch" else initial)
        assert entity.vector_lock_token is None and entity.vector_locked_until is None
        assert not await session.scalar(select(KnowledgeChunk.graph_indexed))
    result = (await BackgroundJobRepository().get_by_id(job.id)).to_observation_dict()
    assert result["status"] == "failed" and "管理权" in result["error"]


@pytest.mark.parametrize("step", ["neo4j", "postgres"])
async def test_graph_structure_requires_management_until_published(indexed_document, monkeypatch, step):
    """外部写入或等待分块行锁时撤权，PG 不得发布提及。重新授权后补写不能重复关系。"""
    kb, sessions, graph = indexed_document
    extracted = normalize_extraction_result({"entities": [{"text": "进展"}], "relations": []}, "llm")
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeBase).values(additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}})
        )
        await session.execute(update(KnowledgeChunk).values(extraction_result=extracted))
        await session.execute(update(KnowledgeGraphEntity).values(vector_status="indexed"))
    monkeypatch.setattr(GraphExtractorFactory, "create", lambda *_: SimpleNamespace(extractor_type="llm"))
    monkeypatch.setattr(MilvusGraphVectorStore, "upsert_graph_records", AsyncMock())
    write_graph = KnowledgeGraphService.write_chunk_graph
    loop = asyncio.get_running_loop()

    def write_then_revoke(*args, **kwargs):
        result = write_graph(*args, **kwargs)
        asyncio.run_coroutine_threadsafe(revoke(sessions), loop).result(timeout=5)
        return result

    job = await graph_build.start_graph_build(kb.kb_id, operator_id="editor")
    async with asyncio.timeout(15), sessions() as gate, asyncio.TaskGroup() as tasks:
        if step == "postgres":
            await gate.scalar(select(KnowledgeChunk).with_for_update())
            worker = tasks.create_task(process_background_job({}, job.id))
            await wait_for_lock(gate, worker)
            await revoke(sessions)
            await gate.rollback()
        else:
            with monkeypatch.context() as interruption:
                interruption.setattr(KnowledgeGraphService, "write_chunk_graph", write_then_revoke)
                await process_background_job({}, job.id)
    result = (await BackgroundJobRepository().get_by_id(job.id)).to_observation_dict()
    assert result["status"] == "failed" and "管理权" in result["error"]
    async with sessions.begin() as session:
        assert list(await session.scalars(select(KnowledgeGraphEntityMention.entity_id))) == ["project"]
        assert list(await session.scalars(select(KnowledgeGraphEntity.entity_id))) == ["project"]
        assert not await session.scalar(select(KnowledgeChunk.graph_structure_indexed))
        await session.execute(update(KnowledgeBase).values(share_config=kb.share_config))
    with pytest.raises(StateConflictError, match="全库"):
        await graph_build.reconcile_graph_build(kb.kb_id, mode="failed", operator_id="editor")
    retry = await graph_build.start_graph_build(kb.kb_id, operator_id="editor")
    await process_background_job({}, retry.id)
    assert (await BackgroundJobRepository().get_by_id(retry.id)).status == "success"
    async with sessions() as session:
        assert len(list(await session.scalars(select(KnowledgeGraphEntityMention)))) == 1
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "ready"
        assert await session.scalar(select(KnowledgeChunk.graph_indexed))
    links = "MATCH (n:Chunk {kb_id:$kb})-[:MENTIONS]->(e {name:'进展'}) RETURN count(*) AS count"
    assert await asyncio.to_thread(graph, links) == [{"count": 1}]


async def test_graph_embedding_cannot_publish_after_revocation(indexed_document, monkeypatch):
    """向量生成期间撤权，外部集合不应收到向量，后台作业应释放记录。"""
    kb, sessions, _ = indexed_document
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeBase).values(additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}})
        )
        await session.execute(update(KnowledgeChunk).values(graph_structure_indexed=True))

    async def embed(*_args, **_kwargs):
        await revoke(sessions)
        return [[0.6, 0.8]]

    received = []
    monkeypatch.setattr(GraphExtractorFactory, "create", lambda *_: SimpleNamespace(extractor_type="llm"))
    monkeypatch.setattr(storage.select_embedding_model("test:embedding"), "abatch_encode", embed)
    monkeypatch.setattr(MilvusGraphVectorStore, "_get_or_create_entity_collection", lambda *_: SimpleNamespace(upsert=received.append))
    job = await graph_build.start_graph_build(kb.kb_id, operator_id="editor")
    async with asyncio.timeout(10):
        await process_background_job({}, job.id)
    result = (await BackgroundJobRepository().get_by_id(job.id)).to_observation_dict()
    assert result["status"] == "failed" and "管理权" in result["error"]
    assert not received
    async with sessions() as session:
        entity = await session.scalar(select(KnowledgeGraphEntity))
        assert entity.vector_status != "indexed" and entity.vector_lock_token is None


async def test_graph_outage_does_not_block_publication(indexed_document, monkeypatch):
    """图谱停用与正文一起提交，Neo4j 断线只影响后台清理。"""
    kb, sessions, graph = indexed_document
    executor = await knowledge_base.get_executor_for_type("milvus")
    job_id = await submit_edit(kb)
    with monkeypatch.context() as failure:
        failure.setattr(executor.graph_service.driver, "session", Mock(side_effect=RuntimeError("graph unavailable")))
        await process_background_job({}, job_id)
        assert (await BackgroundJobRepository().get_by_id(job_id)).status == "success"
        assert (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"] == "新正文"
        await process_knowledge_projections()
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "stale"
        queued = await session.scalar(select(KnowledgeProjectionOutbox).where(KnowledgeProjectionOutbox.operation == "graph_cleanup"))
        assert queued.status == "pending" and queued.last_error
    assert await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb}) RETURN n")
    assert queued.event_key in await process_knowledge_projections()
    assert not await asyncio.to_thread(graph, "MATCH (n:Chunk {kb_id:$kb}) RETURN n")


async def test_publish_rolls_back_file_if_library_stats_fail(indexed_document):
    """统计提交失败时，文件、图谱和回收事件也必须回滚，用户可直接重试。"""
    kb, sessions, _ = indexed_document
    client = get_minio_client()
    objects = await object_metadata(client, client.KB_BUCKETS["parsed"])
    job_id = await submit_edit(kb)
    async with sessions.begin() as session:
        await session.execute(
            text(
                "ALTER TABLE knowledge_bases ADD CONSTRAINT reject_publication "
                "CHECK ((additional_params->'stats'->>'pending_index_count')::int IS DISTINCT FROM 1)"
            )
        )
    await process_background_job({}, job_id)
    assert (await BackgroundJobRepository().get_by_id(job_id)).status == "failed"
    assert await object_metadata(client, client.KB_BUCKETS["parsed"]) == objects
    async with sessions.begin() as session:
        file = await session.scalar(select(KnowledgeFile))
        assert file.processing_job_id is None and file.projection_status == "ready" and file.status == "indexed"
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "ready"
        assert not await session.scalar(select(KnowledgeProjectionOutbox).where(KnowledgeProjectionOutbox.generation == 2))
        stats = (await session.scalar(select(KnowledgeBase))).additional_params["stats"]
        assert stats == await KnowledgeFileRepository().query_kb_file_stats(kb.kb_id, session=session)
        await session.execute(text("ALTER TABLE knowledge_bases DROP CONSTRAINT reject_publication"))
    assert (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"] == "项目周报"
    retry = await submit_edit(kb)
    await process_background_job({}, retry)
    assert (await BackgroundJobRepository().get_by_id(retry)).status == "success"
    assert (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"] == "新正文"


async def test_reparse_rechecks_authorization_before_publishing(library, monkeypatch):
    """重新解析开始时有权，提交账号在解析产物写完后注销，不得发布新正文。"""
    kb, sessions = library
    client = get_minio_client()
    upload = client.aupload_file

    async def upload_then_delete(**kwargs):
        result = await upload(**kwargs)
        await revoke(sessions, delete=True)
        return result

    monkeypatch.setattr(client, "aupload_file", upload_then_delete)
    submitted = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action="reparse")
    await process_background_job({}, submitted["job_id"])
    job = await BackgroundJobRepository().get_by_id(submitted["job_id"])
    assert job.status == "failed" and "账号" in job.to_observation_dict()["error"]
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert file.status == "parsed" and file.markdown_file.endswith("/old/document.md")
    assert file.processing_job_id is None and file.processing_owner is None
    bucket = client.KB_BUCKETS["parsed"]
    assert len(await object_metadata(client, bucket, f"{kb.kb_id}/parsed/report/")) == 1
    assert await documents.read_markdown_from_minio(file.markdown_file) == "项目周报"
    assert await client.adownload_file(bucket, f"{kb.kb_id}/original/report/report.md") == b"source"


@pytest.mark.parametrize("change", ["cancel", "lease", "revoke", "commit_cancel", "commit_revoke", "commit_expired", "failed_parse"])
async def test_reparse_keeps_visible_version_on_interruption(indexed_document, monkeypatch, change):
    """解析期间允许读取、续租和撤权，提交遇到取消、失租或降权时保留旧版本。"""
    from yuxi.modules.documents import service as parsing

    kb, sessions, _ = indexed_document
    jobs = BackgroundJobRepository()
    submitted = await document_resets.submit_document_reset(kb.kb_id, "report", action="reparse", operator_id="editor")
    job_id = submitted["job_id"]
    before = await KnowledgeFileRepository().get_by_file_id("report")
    client = get_minio_client()
    objects = await object_metadata(client, client.KB_BUCKETS["parsed"])

    async def parse(**kwargs):
        await client.aupload_file(kwargs["image_bucket"], kwargs["image_prefix"] + "photo.png", b"new")
        job = await jobs.get_by_id(job_id)
        assert await jobs.renew_lease(job_id, worker_id=job.worker_id, lease_seconds=30) == (True, False)
        assert (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"] == "项目周报"
        await assert_searchable(kb)
        if change == "revoke":
            await revoke(sessions)
        elif change == "lease":
            await expire_job(sessions, job_id)
        elif change == "cancel":
            await jobs.request_cancel(job_id)
        elif change == "failed_parse":
            raise ValueError("解析失败")
        return "不应发布"

    finish = BackgroundJobRepository.finish_owned

    async def interrupt_publication(repo, *args, **kwargs):
        if kwargs["status"] == "success":
            if change == "commit_cancel":
                await jobs.request_cancel(job_id)
            elif change == "commit_revoke":
                await revoke(sessions)
            elif change == "commit_expired":
                publish = kwargs["before_finish"]

                async def expire_after_write(session, record):
                    await publish(session, record)
                    record.lease_expires_at = utc_now() - timedelta(seconds=1)

                kwargs["before_finish"] = expire_after_write
        return await finish(repo, *args, **kwargs)

    monkeypatch.setattr(BackgroundJobRepository, "finish_owned", interrupt_publication)
    parser = AsyncMock(side_effect=parse)
    monkeypatch.setattr(parsing, "parse_to_hosted_markdown", parser)
    async with asyncio.timeout(15):
        await process_background_job({}, job_id)
    parser.assert_awaited_once()
    if change == "commit_expired":
        assert (await jobs.get_by_id(job_id)).status == "running"
        await expire_job(sessions, job_id)
    job = await jobs.get_by_id(job_id)
    assert job.status == ("cancelled" if change.endswith("cancel") else "failed")
    if change.endswith("revoke"):
        assert "管理权" in job.to_observation_dict()["error"]
    assert await object_metadata(client, client.KB_BUCKETS["parsed"]) == objects
    after = await KnowledgeFileRepository().get_by_file_id("report")
    assert (after.generation, after.active_generation, after.markdown_file) == (
        before.generation,
        before.active_generation,
        before.markdown_file,
    )
    assert after.status == "indexed" and after.processing_job_id is None
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "ready"
    await assert_searchable(kb)


async def test_lost_publication_acknowledgement_preserves_new_body(library, monkeypatch):
    """终态实际提交但响应丢失，失败收尾不得把新正文当作半成品。"""
    kb, _ = library
    job_id = await submit_edit(kb)
    finish = BackgroundJobRepository.finish_owned

    async def lose_response(repo, *args, **kwargs):
        done = await finish(repo, *args, **kwargs)
        if done and kwargs["status"] == "success":
            raise ConnectionError("提交确认丢失")
        return done

    monkeypatch.setattr(BackgroundJobRepository, "finish_owned", lose_response)
    await process_background_job({}, job_id)
    assert (await BackgroundJobRepository().get_by_id(job_id)).status == "success"
    await process_knowledge_projections()
    assert (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"] == "新正文"


async def test_legacy_edit_keeps_original_image_until_parse_is_cleared(library, editor_http):
    """旧版本编辑过的正文和图片分属两次写入。再次编辑保留图片，清除解析才回收。"""
    kb, sessions = library
    client = get_minio_client()
    bucket = client.KB_BUCKETS["images"]
    base = f"/knowledge/knowledge-bases/{kb.kb_id}"
    image = "kb-images/report/" + "a" * 32 + "/photo.png"
    await client.aupload_file(bucket, f"{kb.kb_id}/{image}", b"legacy")
    content = f"![原图](/api{base}/images/{image})"
    await client.aupload_file(bucket, f"{kb.kb_id}/parsed/report/old/document.md", content.encode())
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeFile.image_attempt)) is None
    url = f"{base}/documents/report/markdown"
    for n in range(2):
        current = (await editor_http.get(url)).json()
        assert (await editor_http.get(f"{base}/images/{image}")).content == b"legacy"
        result = await editor_http.post(url, json={"content": f"{content} 第{n}版", "expected_revision": current["revision"]})
        await process_background_job({}, result.json()["job_id"])
        assert (await BackgroundJobRepository().get_by_id(result.json()["job_id"])).status == "success"
        await process_knowledge_projections()
    assert (await editor_http.get(f"{base}/images/{image}")).content == b"legacy"
    request = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action="clear_parse")
    await process_background_job({}, request["job_id"])
    assert (await editor_http.get(f"{base}/images/{image}")).status_code == 404
    await process_knowledge_projections()
    assert await client.astat_file(bucket, f"{kb.kb_id}/{image}") is None


async def test_parse_without_old_body_retires_images_once(library):
    """正文指针丢失后重新解析，再编辑不能和旧图片的回收记录冲突。"""
    kb, sessions = library
    client = get_minio_client()
    bucket = client.KB_BUCKETS["images"]
    image = f"{kb.kb_id}/kb-images/report/old/photo.png"
    await client.aupload_file(bucket, image, b"picture")
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeFile).values(markdown_file=None, image_attempt="old", status="uploaded"))
    request = await document_resets.submit_document_reset(kb.kb_id, "report", operator_id="editor", action="reparse")
    await process_background_job({}, request["job_id"])
    assert (await BackgroundJobRepository().get_by_id(request["job_id"])).status == "success"
    edit = await submit_edit(kb)
    await process_background_job({}, edit)
    assert (await BackgroundJobRepository().get_by_id(edit)).status == "success"
    assert await client.astat_file(bucket, image)
    assert len(await process_knowledge_projections()) == 2
    assert await client.astat_file(bucket, image) is None


async def test_markdown_cleanup_retries_old_body_only(library, monkeypatch):
    """编辑发布后丢失旧正文删除响应，重试必须保留新正文和已有图片。"""
    kb, sessions = library
    client = get_minio_client()
    bucket = client.KB_BUCKETS["parsed"]
    old = f"{kb.kb_id}/parsed/report/old/document.md"
    image = f"{kb.kb_id}/kb-images/report/old/photo.png"
    await client.aupload_file(bucket, image, b"picture")
    job_id = await submit_edit(kb)
    # 文件没有入库过。回收旧正文不依赖向量服务。
    monkeypatch.setattr(knowledge_base, "get_cleanup_executor", AsyncMock(side_effect=AssertionError("没有索引需要回收")))
    with monkeypatch.context() as down:
        down.setattr(client, "adelete_file", AsyncMock(side_effect=ConnectionError("unavailable")))
        await process_background_job({}, job_id)
        assert (await BackgroundJobRepository().get_by_id(job_id)).status == "success"
        assert not await process_knowledge_projections()
        assert await client.astat_file(bucket, old)
    async with sessions() as session:
        pending = (await session.scalars(select(KnowledgeProjectionOutbox))).one()
        assert pending.status == "pending" and pending.retired_parse == {"markdown": "old"}
    assert await process_knowledge_projections() == [pending.event_key]
    assert await client.astat_file(bucket, old) is None
    assert await client.adownload_file(bucket, image) == b"picture"
    assert (await document_resets.read_markdown_for_edit(kb.kb_id, "report"))["content"] == "新正文"


async def test_interrupted_parser_cannot_publish_unreferenced_images(library, editor_http, monkeypatch):
    """模拟进程退出。旧图可读，写入中的图片和异常遗留图片不得通过代理访问。"""
    from yuxi.modules.documents import service as parsing

    class ExitWorker(BaseException):
        pass

    kb, sessions = library
    client = get_minio_client()
    bucket = client.KB_BUCKETS["parsed"]
    old_image = f"{kb.kb_id}/kb-images/report/old/photo.png"
    await client.aupload_file(bucket, old_image, b"old")
    before = await object_metadata(client, bucket)
    async with sessions.begin() as session:
        await session.execute(update(KnowledgeFile).values(status="error_parsing"))

    unpublished = []

    async def exit_after_image(*, image_bucket, image_prefix, **kwargs):
        key = image_prefix + "photo.png"
        await client.aupload_file(image_bucket, key, b"new")
        assert await asyncio.wait_for(process_knowledge_projections(), timeout=3) == []
        assert await client.adownload_file(image_bucket, key) == b"new"
        assert sessions.kw["bind"].pool.checkedout() == 0
        unpublished.append(f"/knowledge/knowledge-bases/{kb.kb_id}/images/" + key.split("/", 1)[1])
        assert (await editor_http.get(unpublished[0])).status_code == 404
        raise ExitWorker

    monkeypatch.setattr(parsing, "parse_to_hosted_markdown", exit_after_image)
    executor = await knowledge_base.get_executor_for_type("milvus")
    with pytest.raises(ExitWorker):
        await executor.parse_file(await _claim_report(kb, "parse"), additional_params={})
    assert not await process_knowledge_projections()
    assert len(await object_metadata(client, bucket)) == len(before) + 1
    assert (await editor_http.get(unpublished[0])).status_code == 404
    old = await editor_http.get(f"/knowledge/knowledge-bases/{kb.kb_id}/images/kb-images/report/old/photo.png")
    assert old.status_code == 200 and old.content == b"old"


@pytest.mark.parametrize("action", ["delete", "index"])
async def test_library_write_rechecks_manager_after_lock_wait(library, editor_http, action):
    """HTTP 鉴权后撤销管理权，等待库锁的请求不得删除整库或登记排他任务。"""
    kb, sessions = library
    path = f"/knowledge/knowledge-bases/{kb.kb_id}"
    async with sessions.begin() as gate:
        current = await gate.scalar(select(KnowledgeBase).with_for_update())
        operation = (
            editor_http.delete(path) if action == "delete" else editor_http.post(f"{path}/documents/index", json={"file_ids": ["report"]})
        )
        request = asyncio.create_task(operation)
        await asyncio.wait_for(wait_for_lock(gate, request), 5)
        current.share_config = {**current.share_config, "manage_scope": None}
    assert (await request).status_code == 403
    async with sessions() as session:
        assert (await session.scalar(select(KnowledgeBase))).deleted_at is None
        assert await session.scalar(select(KnowledgeProjectionOutbox)) is None
        assert await session.scalar(select(BackgroundJobRecord)) is None


@pytest.mark.parametrize("first", ["knowledge_base_deleted", "file_deleted"])
async def test_delete_library_removes_graph_in_either_event_order(indexed_document, editor_http, first):
    """即使已有文件清理事件，整库删除也须清除没有文件记录的图谱。"""
    kb, sessions, graph = indexed_document
    await _delete_report(editor_http, kb.kb_id)
    response = await editor_http.delete(f"/knowledge/knowledge-bases/{kb.kb_id}")
    assert response.status_code == 200
    async with sessions.begin() as session:
        await session.execute(
            update(KnowledgeProjectionOutbox)
            .where(KnowledgeProjectionOutbox.operation == first)
            .values(updated_at=utc_now() - timedelta(minutes=1))
        )

    await process_knowledge_projections()
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeBase)) is None
        assert await session.scalar(select(KnowledgeFile)) is None
        events = list(await session.scalars(select(KnowledgeProjectionOutbox)))
        assert {item.operation for item in events if item.status == "applied"} >= {"knowledge_base_deleted", "file_deleted"}
    assert not await asyncio.to_thread(graph, "MATCH (n:MilvusKB {kb_id:$kb}) RETURN n")


@pytest.mark.parametrize("failure", ["neo4j", "directory"])
async def test_delete_library_retries_without_losing_tombstones(indexed_document, editor_http, monkeypatch, tmp_path, failure):
    """图数据库断线、工作目录无法删除时保留墓碑。下一轮重试能处理已完成的一部分清理。"""
    import socket

    from neo4j import GraphDatabase

    kb, sessions, graph = indexed_document
    executor = await knowledge_base.get_executor_for_type("milvus")
    monkeypatch.setattr(executor, "work_dir", str(tmp_path))
    protected = tmp_path / "other"
    protected.mkdir()
    work = tmp_path / kb.kb_id
    response = await editor_http.delete(f"/knowledge/knowledge-bases/{kb.kb_id}")
    assert response.status_code == 200
    if failure == "neo4j":
        # 只占用端口，不监听连接。测试走真实驱动的连接失败路径。
        with socket.socket() as port, monkeypatch.context() as disconnected:
            port.bind(("127.0.0.1", 0))
            with GraphDatabase.driver(f"bolt://127.0.0.1:{port.getsockname()[1]}", max_transaction_retry_time=0) as driver:
                disconnected.setattr(executor.graph_service.connection, "driver", driver)
                await process_knowledge_projections()
        assert await asyncio.to_thread(graph, "MATCH (n:MilvusKB {kb_id:$kb}) RETURN n")
    else:
        work.symlink_to(protected, target_is_directory=True)
        await process_knowledge_projections()
        assert protected.is_dir()
        work.unlink()

    cleanup = select(KnowledgeProjectionOutbox).where(KnowledgeProjectionOutbox.operation == "knowledge_base_deleted")
    async with sessions() as session:
        event = await session.scalar(cleanup)
        assert event.status == "pending" and event.last_error and event.applied_at is None
        assert (await session.scalar(select(KnowledgeBase))).deleted_at is not None
        assert (await session.scalar(select(KnowledgeFile))).deleted_at is not None
    work.mkdir()
    assert event.event_key in await process_knowledge_projections()
    assert not await process_knowledge_projections()
    async with sessions() as session:
        event = await session.scalar(cleanup)
        assert event.status == "applied" and event.last_error is None and event.applied_at
        assert await session.scalar(select(KnowledgeBase)) is None
        assert await session.scalar(select(KnowledgeFile)) is None
    assert not await asyncio.to_thread(graph, "MATCH (n:MilvusKB {kb_id:$kb}) RETURN n")
    assert not work.exists() and protected.is_dir()
    assert kb.kb_id not in executor.collections


async def test_delete_library_cannot_purge_when_event_acknowledgement_fails(library, editor_http):
    """外部清理成功但 PG 拒绝确认时，库和文件墓碑随事件确认一起回滚。"""
    kb, sessions = library
    response = await editor_http.delete(f"/knowledge/knowledge-bases/{kb.kb_id}")
    assert response.status_code == 200
    async with sessions.begin() as session:
        await session.execute(
            text(
                "ALTER TABLE knowledge_projection_outbox ADD CONSTRAINT fail_ack "
                "CHECK (operation <> 'knowledge_base_deleted' OR status = 'pending')"
            )
        )
    assert await process_knowledge_projections() == []
    async with sessions.begin() as session:
        event = await session.scalar(
            select(KnowledgeProjectionOutbox).where(KnowledgeProjectionOutbox.operation == "knowledge_base_deleted")
        )
        assert event.status == "pending" and event.applied_at is None and event.last_error == "IntegrityError"
        assert await session.scalar(select(KnowledgeBase.deleted_at)) is not None
        assert await session.scalar(select(KnowledgeFile.deleted_at)) is not None
        await session.execute(text("ALTER TABLE knowledge_projection_outbox DROP CONSTRAINT fail_ack"))
    assert event.event_key in await process_knowledge_projections()
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeBase)) is None
        assert await session.scalar(select(KnowledgeFile)) is None


async def test_delete_library_keeps_other_library_with_same_prefix(indexed_document, editor_http):
    """核对同前缀的两个库。旧节点只有库标签，带明确归属的节点以所属库为准。"""
    from yuxi.modules.knowledge.graphs.graph_utils import graph_entity_collection_name, graph_triple_collection_name

    kb, sessions, graph = indexed_document
    source = safe_neo4j_label(kb.kb_id)
    other = safe_neo4j_label(f"{source}_other")
    keep = KnowledgeBase(
        kb_id=other, name=other, kb_type="milvus", embedding_model_spec=kb.embedding_model_spec, share_config=kb.share_config
    )
    client = get_minio_client()
    bucket = client.KB_BUCKETS["documents"]
    markdown = await client.aupload_file(bucket, f"{other}/parsed/kept/document.md", "项目周报".encode())
    async with sessions.begin() as session:
        session.add(keep)
        await session.flush()
        session.add(KnowledgeFile(file_id="kept", kb_id=other, filename="report.md", markdown_file=markdown.url, status="parsed"))
    executor = await knowledge_base.get_executor_for_type("milvus")
    vectors = await executor.graph_service.get_graph_vector_store()

    def vector_counts(kb_id):
        counts = []
        for name in (kb_id, graph_entity_collection_name(kb_id), graph_triple_collection_name(kb_id)):
            if not milvus.utility.has_collection(name, using=executor.connection_alias):
                counts.append(None)
                continue
            collection = milvus.Collection(name, using=executor.connection_alias)
            collection.load()
            counts.append(collection.query(expr="", output_fields=["count(*)"], consistency_level="Strong")[0]["count(*)"])
        return counts

    def drop_other_collection():
        executor.collections.pop(other, None)
        if milvus.utility.has_collection(other, using=executor.connection_alias):
            milvus.utility.drop_collection(other, using=executor.connection_alias)

    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(delete_cached_kb_config, other)
        cleanup.push_async_callback(asyncio.to_thread, drop_other_collection)
        for label in (source, other):
            cleanup.push_async_callback(asyncio.to_thread, graph, f"MATCH (n:MilvusKB:`{label}`) DETACH DELETE n")
            cleanup.push_async_callback(asyncio.to_thread, vectors.drop_graph_collections, label)
            for kind, record in (
                ("entity", {"id": "project", "content": "项目"}),
                ("triple", {"id": "link", "content": "项目进展", "source_id": "project", "target_id": "progress"}),
            ):
                await vectors.upsert_graph_records(
                    kb_id=label, embedding_model_spec=kb.embedding_model_spec, record_type=kind, records=[record]
                )
        job = await document_actions.submit_document_action(
            kb_info=keep, file_ids=["kept"], params={"chunk_preset_id": "general"}, operator_id="editor", action="index"
        )
        await process_background_job({}, job["job_id"])
        await assert_searchable(keep)
        await asyncio.to_thread(graph, f"UNWIND range(1, 1001) AS i CREATE (:Entity:MilvusKB:`{source}` {{name: toString(i)}})")
        await asyncio.to_thread(
            graph,
            f"CREATE (a:Entity:MilvusKB:`{other}`:`{source}` {{kb_id:'{other}'}})"
            f"-[:RELATION]->(b:Entity:MilvusKB:`{other}` {{kb_id:'{other}'}})",
        )
        for label in (source, other):
            assert await asyncio.to_thread(vector_counts, label) == [1, 1, 1]

        response = await editor_http.delete(f"/knowledge/knowledge-bases/{source}")
        assert response.status_code == 200
        assert f"knowledge_base:{source}:deleted" in await process_knowledge_projections()
        assert not await asyncio.to_thread(graph, f"MATCH (n:MilvusKB:`{source}`) WHERE NOT n:`{other}` RETURN n LIMIT 1")
        assert await asyncio.to_thread(graph, f"MATCH (:`{other}`)-[r:RELATION]->(:`{other}`) RETURN count(r) AS edges") == [{"edges": 1}]
        assert await asyncio.to_thread(vector_counts, source) == [None, None, None]
        assert await asyncio.to_thread(vector_counts, other) == [1, 1, 1]
        assert not await object_metadata(client, bucket, f"{source}/")
        assert await client.adownload_file(bucket, f"{other}/parsed/kept/document.md") == "项目周报".encode()
        await assert_searchable(keep)
