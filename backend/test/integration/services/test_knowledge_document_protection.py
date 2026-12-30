"""用独立库、桶和集合核对文档作业能否替换原有检索结果。"""

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from test.integration.support.postgres_schema import isolated_schema
from yuxi.infrastructure.minio import get_minio_client, object_urls
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.redis import close_async_redis_client
from yuxi.migrations.schema import create_business_tables, create_knowledge_tables
from yuxi.modules.background_jobs.repository import BackgroundJobRepository
from yuxi.modules.identity.models import User
from yuxi.modules.knowledge.cache import delete_cached_kb_config
from yuxi.modules.knowledge.implementations import milvus
from yuxi.modules.knowledge.models import (
    KnowledgeBase,
    KnowledgeFile,
    KnowledgeProjectionOutbox,
)
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.runtime import knowledge_base
from yuxi.modules.knowledge.services import document_actions, document_resets, documents
from yuxi.modules.knowledge.services.projection_cleanup import process_knowledge_projections
from yuxi.modules.knowledge.storage import milvus as storage
from yuxi.modules.models.embed import select_embedding_model
from yuxi.workers.background_jobs import process_background_job

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def library(monkeypatch):
    """固定向量和领取时机，作业、分块、写入、查询和清理均使用真实服务。"""
    async with isolated_schema("pytest_kb_docs") as (kb_id, _, postgres), AsyncExitStack() as cleanup:
        await create_knowledge_tables(postgres)
        await create_business_tables(postgres)
        monkeypatch.setattr(pg_manager, "get_async_session_context", postgres.get_async_session_context)
        monkeypatch.setattr(document_actions, "dispatch_job", AsyncMock())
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
    """等待 Milvus 可见后，核对向量命中与原分块身份。"""
    async with asyncio.timeout(15):
        while not (hits := await knowledge_base.aquery("周报", kb.kb_id)):
            await asyncio.sleep(0.2)
    assert [(item["content"], item["metadata"]["generation"]) for item in hits] == [("项目周报", 2)]


@pytest.mark.parametrize("rebuild", [False, True], ids=["first", "rebuild"])
async def test_no_qa_pairs_never_publish_an_empty_generation(library, rebuild):
    """单行周报没有问答对。首次入库和重新入库都提示检查规则，不清理活动版本。"""
    kb, sessions = library
    if rebuild:
        assert (await index(kb, "general"))["status"] == "success"
        await assert_searchable(kb)
    before = await KnowledgeFileRepository().get_by_file_id("report")
    job = await index(kb, "qa")
    assert job["status"] == "failed"
    assert "分块规则" in job["error"] and "分块规则" in job["result"]["items"][0]["error"]
    file = await KnowledgeFileRepository().get_by_file_id("report")
    assert file.status == "error_indexing" and "分块规则" in file.error_message
    assert file.active_generation == before.active_generation and file.building_generation is None
    assert (file.chunk_count, file.token_count, file.markdown_file) == (before.chunk_count, before.token_count, before.markdown_file)
    async with sessions() as session:
        assert list(await session.scalars(select(KnowledgeProjectionOutbox.generation))) == ([1] if rebuild else [])
    assert len(await process_knowledge_projections()) == int(rebuild)
    chunks = await KnowledgeChunkRepository().list_by_file_id("report")
    assert [chunk.content for chunk in chunks] == (["项目周报"] if rebuild else [])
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


async def test_empty_generation_cannot_displace_active_generation_at_commit(library):
    """即使调用方跳过分块校验，发布事务也不能切换版本或登记清理。"""
    kb, sessions = library
    files = KnowledgeFileRepository()
    await files.update_fields_if_status(kb_id=kb.kb_id, file_id="report", allowed_statuses={"parsed"}, data={"status": "indexing"})
    generation = await files.begin_index_generation(kb_id=kb.kb_id, file_id="report")
    with pytest.raises(ValueError, match="分块"):
        await files.finish_index_generation(kb_id=kb.kb_id, file_id="report", generation=generation, chunk_count=0, token_count=0)
    assert (await files.get_by_file_id("report")).active_generation == 1
    async with sessions() as session:
        assert await session.scalar(select(KnowledgeProjectionOutbox)) is None
