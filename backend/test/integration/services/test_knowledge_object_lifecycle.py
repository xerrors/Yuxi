"""真实 PostgreSQL 与 MinIO 的知识原件和派生产物生命周期。"""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from test.support.storage import object_metadata
from test.integration.support.postgres_schema import isolated_schema
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.migrations.schema import create_knowledge_tables
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeFile, KnowledgeImport
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def database(monkeypatch):
    """数据库用例拥有独立 Schema，不依赖运行中的 API 或 worker。"""
    async with isolated_schema("pytest_object_lifecycle") as (_, engine, manager):
        await create_knowledge_tables(manager)
        async with engine.begin() as connection:
            await connection.run_sync(lambda conn: BackgroundJobRecord.__table__.create(conn, checkfirst=True))
        sessions = manager.AsyncSession

        @asynccontextmanager
        async def transaction():
            """被测服务拥有提交点。"""
            async with sessions() as session, session.begin():
                yield session

        monkeypatch.setattr(pg_manager, "get_async_session_context", transaction)
        async with sessions() as session, session.begin():
            session.add(KnowledgeBase(kb_id="kb-test", name="test", kb_type="milvus"))
        yield sessions


@pytest_asyncio.fixture
async def object_storage(monkeypatch):
    """真实 MinIO 使用独立桶，只清理本例创建的对象。"""
    from yuxi.infrastructure.minio.client import MinIOClient
    from yuxi.modules.knowledge import base
    from yuxi.modules.knowledge.services import uploads

    client = MinIOClient()
    bucket = f"pytest-knowledge-{uuid4().hex}"
    client.KB_BUCKETS = {"documents": bucket, "parsed": bucket, "images": bucket}
    monkeypatch.setattr(MinIOClient, "KB_BUCKETS", client.KB_BUCKETS)
    for module in (base, uploads):
        monkeypatch.setattr(module, "get_minio_client", lambda: client)
    await asyncio.to_thread(client.ensure_bucket_exists, bucket)
    try:
        yield client
    finally:
        await client.adelete_objects_by_prefix(bucket, "")
        await asyncio.to_thread(client.client.remove_bucket, bucket)


async def test_file_resource_cleanup_removes_office_preview(database, object_storage):
    """删除单文件必须回收独立 preview 前缀下的缓存。"""
    from yuxi.modules.knowledge.base import KnowledgeExecutor

    client = object_storage
    bucket = client.KB_BUCKETS["documents"]
    source = await client.aupload_file(bucket, "kb-test/original/file-test/source.docx", b"office")
    async with database.begin() as session:
        path = f"minio://{source.bucket_name}/{source.object_name}"
        session.add(KnowledgeFile(file_id="file-test", kb_id="kb-test", filename="report.docx", path=path))
    for key in ("kb-test/preview/file-test.pdf", "kb-test/parsed/file-test/attempt/content.md", "kb-test/kb-images/file-test/image.png"):
        await client.aupload_file(bucket, key, b"derived")
    await KnowledgeFileRepository().mark_deleted(kb_id="kb-test", file_id="file-test")
    await KnowledgeExecutor.cleanup_file_resources(None, "kb-test", "file-test")
    assert await object_metadata(client, bucket) == []


async def test_chunk_stats_cleanup_checks_ownership_after_deletion(database):
    """投影清理可以归零已删除文件的统计，不能改动其他知识库的记录。"""
    async with database.begin() as session:
        session.add(KnowledgeFile(file_id="report", kb_id="kb-test", filename="report.txt", chunk_count=3, token_count=42))
    files = KnowledgeFileRepository()
    await files.mark_deleted(kb_id="kb-test", file_id="report")
    await files.clear_chunk_stats(kb_id="other", file_id="report")
    record = await files.get_by_file_id("report", include_deleted=True)
    assert (record.chunk_count, record.token_count) == (3, 42)
    await files.clear_chunk_stats(kb_id="kb-test", file_id="report")
    record = await files.get_by_file_id("report", include_deleted=True)
    assert (record.chunk_count, record.token_count) == (0, 0)
    assert record.deleted_at is not None


async def test_staging_lifecycle_is_tag_scoped_and_preserves_unrelated_rules(object_storage):
    """回读 MinIO 策略和对象标签，正式原件不进入暂存过期范围。"""
    from minio.commonconfig import ENABLED, Filter
    from minio.lifecycleconfig import Expiration, LifecycleConfig, Rule

    from yuxi.modules.knowledge.services.uploads import STAGING_TAG, stage_document

    client = object_storage
    bucket = client.KB_BUCKETS["documents"]
    unrelated = Rule(ENABLED, rule_filter=Filter(prefix="unrelated/"), rule_id="other-owner", expiration=Expiration(days=30))
    await asyncio.to_thread(client.client.set_bucket_lifecycle, bucket, LifecycleConfig([unrelated]))
    staged = await stage_document(kb_id="kb-test", filename="source.txt", content=b"source")
    original = await client.aupload_file(bucket, "kb-test/original/file/source.txt", b"source")
    rules = (await asyncio.to_thread(client.client.get_bucket_lifecycle, bucket)).rules
    by_id = {rule.rule_id: rule for rule in rules}
    assert by_id["other-owner"] == unrelated
    assert by_id[STAGING_TAG].expiration.days == 7
    assert by_id[STAGING_TAG].rule_filter.tag.key == STAGING_TAG
    assert by_id[STAGING_TAG].rule_filter.tag.value == "true"
    assert dict(await asyncio.to_thread(client.client.get_object_tags, bucket, staged.upload.object_name)) == {STAGING_TAG: "true"}
    assert not await asyncio.to_thread(client.client.get_object_tags, bucket, original.object_name)
    assert await client.adownload_file(bucket, staged.upload.object_name) == b"source"


@pytest.mark.parametrize(
    "reason", ["expired", "invalid_web_path", "invalid_web_name", "cancelled", "cancelled_registration", "rejected_receipt"]
)
async def test_failed_staging_does_not_leave_unregistered_copies(database, object_storage, monkeypatch, reason):
    """暂存失效、登记失败或提交前取消时，收回副本，保留可重试的暂存对象。"""
    from minio.error import S3Error

    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document
    from yuxi.shared.errors import InvalidInputError

    client = object_storage
    monkeypatch.setattr(imports, "get_minio_client", lambda: client)
    first = await stage_document(kb_id="kb-test", filename="first.txt", content=b"first")
    second = await stage_document(kb_id="kb-test", filename="second.txt", content=b"second")
    bucket = first.upload.bucket_name
    items = [f"minio://{bucket}/{item.upload.object_name}" for item in (first, second)]
    params = {"content_hashes": {items[0]: first.content_hash, items[1]: second.content_hash}}
    if reason == "expired":
        await client.adelete_file(bucket, second.upload.object_name)
        expected = S3Error
    elif reason == "cancelled":
        upload = client.aupload_file
        request = asyncio.current_task()

        async def cancel_after_write(**kwargs):
            """对象已写入，客户端还未收到上传结果。"""
            result = await upload(**kwargs)
            request.cancel()
            await asyncio.sleep(0)
            return result

        monkeypatch.setattr(client, "aupload_file", cancel_after_write)
        expected = asyncio.CancelledError
    elif reason == "cancelled_registration":
        lock = imports.DirectoryRepository.lock_import

        async def cancel_after_lock(self, session, operator_id, identity):
            """两份原件均已转存，此时取消会回滚登记事务。"""
            await lock(self, session, operator_id, identity)
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        monkeypatch.setattr(imports.DirectoryRepository, "lock_import", cancel_after_lock)
        expected = asyncio.CancelledError
    elif reason == "rejected_receipt":
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        # 隔离表只拒绝最后的回执写入，文件插入和统计更新仍会执行。
        async with database.begin() as db:
            await db.execute(text("ALTER TABLE knowledge_imports ADD CHECK (operator_id <> 'operator')"))
        expected = IntegrityError
    else:
        path = 123 if reason == "invalid_web_path" else items[1]
        params["_preprocessed_map"] = {items[1]: {"path": path, "filename": "http://[", "content_hash": second.content_hash}}
        expected = InvalidInputError
    with pytest.raises(expected):
        await imports.register_import(kb_id="kb-test", items=items, params=params, operator_id="operator")
    assert await object_metadata(client, bucket, "kb-test/original/") == []
    assert await client.adownload_file(bucket, first.upload.object_name) == b"first"
    async with database() as db:
        assert await db.scalar(select(KnowledgeImport)) is None
        assert await db.scalar(select(KnowledgeFile)) is None


@pytest.mark.parametrize("source_kind, lost_ack", [("file", False), ("url", False), ("file", True)], ids=["file", "url", "lost_ack"])
async def test_import_intent_is_minimal_and_replays_after_staging_expires(database, object_storage, monkeypatch, source_kind, lost_ack):
    """回执重放不读取已过期暂存，运行意图只保留执行需要的身份和参数。"""
    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document

    client = object_storage
    monkeypatch.setattr(imports, "get_minio_client", lambda: client)

    async def unavailable(_job_id):
        """提交后首次投递失败，保留真实 pending 作业供回读。"""
        return None

    monkeypatch.setattr(imports, "dispatch_job", unavailable)
    filename = "https://example.test/docs/%E8%B5%84%E6%96%99?q=1" if source_kind == "url" else "source.txt"
    staged = await stage_document(kb_id="kb-test", filename=filename, content=b"source", source=source_kind)
    source = f"minio://{staged.upload.bucket_name}/{staged.upload.object_name}"
    params = {"auto_index": True, "chunk_preset_id": "general"}
    if source_kind == "url":
        params["_preprocessed_map"] = {source: {"path": source, "filename": filename, "content_hash": staged.content_hash, "file_size": 6}}
    else:
        params.update(content_hashes={source: staged.content_hash}, file_sizes={source: 6}, source_paths={source: "folder/source.txt"})
    request = {"kb_id": "kb-test", "items": [source], "params": params, "operator_id": "operator", "import_id": "receipt", "process": True}
    if lost_ack:

        @asynccontextmanager
        async def lose_commit_response():
            """实际提交后丢失确认，调用方只能靠原键重试。"""
            async with database() as session, session.begin():
                yield session
                registered = await session.scalar(select(KnowledgeImport.import_id))
            if registered:
                raise ConnectionError("提交响应丢失")

        with monkeypatch.context() as patch:
            patch.setattr(pg_manager, "get_async_session_context", lose_commit_response)
            with pytest.raises(ConnectionError, match="提交响应丢失"):
                await imports.register_import(**request)
    first = await imports.register_import(**request)
    async with database() as session:
        job = await session.get(BackgroundJobRecord, first["job_id"])
        assert job.status == "pending" and job.handler_version == 2
        assert job.payload == {
            "kb_id": "kb-test",
            "file_ids": [first["items"][0]["file_id"]],
            "params": {"auto_index": True, "chunk_preset_id": "general"},
            "operator_id": "operator",
        }
        assert (await session.scalar(select(KnowledgeImport))).response == first
    # 生命周期最终删除源对象后，幂等请求仍以提交回执为准。
    await client.adelete_file(staged.upload.bucket_name, staged.upload.object_name)
    assert await imports.register_import(**request) == first
    file = await KnowledgeFileRepository().get_by_file_id(first["items"][0]["file_id"])
    from yuxi.infrastructure.minio.object_urls import parse_minio_url

    assert file.file_size == 6 and file.content_hash == staged.content_hash
    if source_kind == "url":
        assert file.original_filename == file.filename == "资料.html"
        assert file.processing_params["content_type"] == "file"
        assert file.processing_params["original_source"] == filename
    else:
        assert file.original_filename == file.filename == filename
        assert file.processing_params["original_source_path"] == "folder/source.txt"
    assert await client.adownload_file(*parse_minio_url(file.path)) == b"source"


async def test_same_fingerprint_reuses_file_and_other_parser_stores_again(database, object_storage, monkeypatch):
    """相同哈希、大小和解析器不再插入第二份；换解析器才是新的处理请求。未解析的重复上传会重新入队。"""

    from sqlalchemy import func

    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document

    monkeypatch.setattr(imports, "get_minio_client", lambda: object_storage)

    async def skip_dispatch(_job_id):
        return None

    monkeypatch.setattr(imports, "dispatch_job", skip_dispatch)
    content = b"same-bytes"

    async def register(import_id, *, filename, process, ocr_engine=None):
        staged = await stage_document(kb_id="kb-test", filename=filename.rsplit("/", 1)[-1], content=content)
        source = f"minio://{staged.upload.bucket_name}/{staged.upload.object_name}"
        params = {
            "content_hashes": {source: staged.content_hash},
            "file_sizes": {source: len(content)},
            "source_paths": {source: filename},
        }
        if ocr_engine:
            params["ocr_engine"] = ocr_engine
        return await imports.register_import(
            kb_id="kb-test",
            items=[source],
            params=params,
            operator_id="operator",
            import_id=import_id,
            process=process,
        )

    first = await register("fingerprint-first", filename="folder/a.txt", process=False)
    async with database.begin() as session:
        # 旧记录只在 minio_url 保存原件地址，重复导入不应解析空的 path。
        original = await session.scalar(select(KnowledgeFile).where(KnowledgeFile.file_id == first["items"][0]["file_id"]))
        original.minio_url, original.path = original.path, None
    second = await register("fingerprint-second", filename="folder/b.txt", process=True)
    assert second["items"][0]["file_id"] == first["items"][0]["file_id"]
    assert len(await object_metadata(object_storage, object_storage.KB_BUCKETS["documents"], "kb-test/original/")) == 1
    async with database() as session:
        job = await session.get(BackgroundJobRecord, second["job_id"])
        assert job.payload["file_ids"] == [first["items"][0]["file_id"]]
        file_count = await session.scalar(
            select(func.count()).select_from(KnowledgeFile).where(KnowledgeFile.is_folder.is_(False), KnowledgeFile.deleted_at.is_(None))
        )
        assert file_count == 1

    third = await register("fingerprint-ocr", filename="folder/c.txt", process=False, ocr_engine="rapidocr")
    assert third["items"][0]["file_id"] != first["items"][0]["file_id"]
    async with database() as session:
        file_count = await session.scalar(
            select(func.count()).select_from(KnowledgeFile).where(KnowledgeFile.is_folder.is_(False), KnowledgeFile.deleted_at.is_(None))
        )
        assert file_count == 2
