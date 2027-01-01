"""真实 PostgreSQL 与 MinIO 的知识原件和派生产物生命周期。"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import null, select

from test.integration.support.postgres_schema import isolated_schema
from test.support.storage import object_metadata
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.migrations.schema import create_knowledge_tables
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.identity.models import Department, User
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeFile, KnowledgeImport
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.services.directories import delete_confirmed

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def database(monkeypatch):
    """数据库用例拥有独立 Schema，不依赖运行中的 API 或 worker。"""
    async with isolated_schema("pytest_object_lifecycle") as (_, engine, manager):
        await create_knowledge_tables(manager)
        async with engine.begin() as connection:
            await connection.run_sync(lambda conn: BackgroundJobRecord.__table__.create(conn, checkfirst=True))
            await connection.run_sync(Department.__table__.create)
            await connection.run_sync(User.__table__.create)
        sessions = manager.AsyncSession

        @asynccontextmanager
        async def transaction():
            """被测服务拥有提交点。"""
            async with sessions() as session, session.begin():
                yield session

        monkeypatch.setattr(pg_manager, "get_async_session_context", transaction)
        async with sessions() as session, session.begin():
            session.add(User(uid="operator", username="operator", role="admin", password_hash="fixture"))
            session.add(
                KnowledgeBase(
                    kb_id="kb-test",
                    name="test",
                    kb_type="milvus",
                    created_by="operator",
                    share_config={"version": 2, "read_scope": {"access_level": "global"}, "manage_scope": None},
                )
            )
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
    target = dict(file_id="file-test", filename="report.docx", parent_id=None, is_folder=False)
    await delete_confirmed("kb-test", [target], "operator")
    await KnowledgeExecutor.cleanup_file_resources(None, "kb-test", "file-test")
    assert await object_metadata(client, bucket) == []


async def test_pending_counts_match_eligible_documents_with_legacy_nulls(database):
    """旧数据保留展示值，待办只计算后台可以领取的文件。"""
    async with database.begin() as session:
        session.add_all(
            [
                KnowledgeFile(kb_id="kb-test", file_id="no-state", filename="a.txt", status=null()),
                KnowledgeFile(kb_id="kb-test", file_id="no-kind", filename="b.txt", status="parsed", is_folder=null()),
                KnowledgeFile(kb_id="kb-test", file_id="new", filename="c.txt", status="uploaded"),
                KnowledgeFile(kb_id="kb-test", file_id="retry", filename="d.txt", status="error_indexing"),
            ]
        )

    files = KnowledgeFileRepository()
    stats = await files.get_kb_file_stats("kb-test")
    assert stats["file_count"] == 4
    assert stats["file_status_counts"] == {"uploaded": 2, "parsed": 1, "error_indexing": 1}
    for action, statuses, expected in [("parse", ["uploaded"], "new"), ("index", ["parsed", "error_indexing"], "retry")]:
        ids = await files.list_file_ids_by_exact_statuses(kb_id="kb-test", operator_id="operator", statuses=statuses)
        assert ids == [expected]
        assert stats[f"pending_{action}_count"] == len(ids)


async def test_delete_excludes_tombstones_from_statistics(database):
    """删除时统计立即生效，异步清理无需改写文件或其他库。"""
    from yuxi.shared.errors import ResourceNotFoundError

    async with database.begin() as session:
        session.add(KnowledgeFile(file_id="report", kb_id="kb-test", filename="report.txt", chunk_count=3, token_count=42))
    files = KnowledgeFileRepository()
    target = dict(file_id="report", filename="report.txt", parent_id=None, is_folder=False)
    with pytest.raises(ResourceNotFoundError):
        await delete_confirmed("other", [target], "operator")
    assert (await files.get_by_file_id("report")).chunk_count == 3
    await delete_confirmed("kb-test", [target], "operator")
    stats = await files.get_kb_file_stats("kb-test")
    assert stats["file_count"] == stats["chunk_count"] == stats["token_count"] == 0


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
        register = imports._register_prepared

        async def cancel_before_commit(**kwargs):
            """两份原件均已转存，此时取消会回滚登记事务。"""
            await register(**kwargs)
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        monkeypatch.setattr(imports, "_register_prepared", cancel_before_commit)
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
    async with database.begin() as session:
        job = await session.get(BackgroundJobRecord, second["job_id"])
        job.status = "success"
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


async def test_concurrent_partial_import_keeps_only_the_published_copy(database, object_storage, monkeypatch):
    """同一请求两次转存都完成后，失败项和重放副本都应清理，成功项只有一份。"""
    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document

    async with database.begin() as session:
        session.add(KnowledgeFile(kb_id="kb-test", file_id="existing", filename="blocked"))
    client = object_storage
    monkeypatch.setattr(imports, "get_minio_client", lambda: client)
    bad = await stage_document(kb_id="kb-test", filename="bad.txt", content=b"bad")
    good = await stage_document(kb_id="kb-test", filename="good.txt", content=b"good")
    bucket = good.upload.bucket_name
    items = [f"minio://{bucket}/{doc.upload.object_name}" for doc in (bad, good)]
    params = {
        "source_paths": {items[0]: "blocked/bad.txt"},
        "content_hashes": {items[0]: bad.content_hash, items[1]: good.content_hash},
    }
    upload, copies_ready = client.aupload_file, asyncio.Barrier(2)

    async def concurrent_copy(**kwargs):
        result = await upload(**kwargs)
        await copies_ready.wait()
        return result

    monkeypatch.setattr(client, "aupload_file", concurrent_copy)
    request = dict(kb_id="kb-test", items=items, params=params, operator_id="operator", import_id="same")
    async with asyncio.timeout(10):
        first, second = await asyncio.gather(imports.register_import(**request), imports.register_import(**request))
    assert first == second and first["status"] == "partial_failed"
    assert first["failed_items"][0]["index"] == 0 and first["items"][0]["index"] == 1
    key = f"kb-test/original/{first['items'][0]['file_id']}/source.txt"
    assert [obj["object_name"] for obj in await object_metadata(client, bucket, "kb-test/original/")] == [key]
    assert await client.adownload_file(bucket, key) == b"good"


@pytest.mark.parametrize("route", ["documents", "documents/add"])
async def test_import_transfers_without_connection_and_rechecks_busy_library(database, object_storage, monkeypatch, route):
    """原件传输不占数据库连接。转存期间有处理任务入队，两个导入入口都应拒绝发布。"""
    from fastapi import FastAPI

    from test.integration.support.module_audit import serve_http
    from yuxi.api.errors import domain_error_handler
    from yuxi.api.routers.knowledge import management
    from yuxi.modules.knowledge.models import KnowledgeProjectionOutbox
    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document
    from yuxi.shared.errors import DomainError

    app = FastAPI()
    app.include_router(management.knowledge)
    app.add_exception_handler(DomainError, domain_error_handler)
    app.dependency_overrides[management.get_admin_user] = lambda: SimpleNamespace(uid="operator", role="admin")
    monkeypatch.setattr(management.knowledge_base_manager, "get_kb_config", AsyncMock(return_value=SimpleNamespace(additional_params={})))
    client = object_storage
    monkeypatch.setattr(imports, "get_minio_client", lambda: client)
    monkeypatch.setattr(imports, "dispatch_job", AsyncMock())
    staged = await stage_document(kb_id="kb-test", filename="file.txt", content=b"source")
    bucket = staged.upload.bucket_name
    source = f"minio://{bucket}/{staged.upload.object_name}"
    upload = client.aupload_file

    async def submit_during_copy(**kwargs):
        assert database.kw["bind"].pool.checkedout() == 0
        result = await upload(**kwargs)
        async with database.begin() as session:
            assert await session.scalar(select(KnowledgeProjectionOutbox)) is None
            session.add(BackgroundJobRecord(id="busy", name="parse", type="knowledge_parse", payload={"kb_id": "kb-test"}))
        return result

    monkeypatch.setattr(client, "aupload_file", submit_during_copy)
    async with serve_http(app) as http:
        response = await http.post(
            f"/knowledge/knowledge-bases/kb-test/{route}",
            json={"items": [source], "params": {"content_hashes": {source: staged.content_hash}}},
        )
    assert response.status_code == 409
    async with database() as session:
        assert await session.scalar(select(KnowledgeImport)) is None
        assert await session.scalar(select(KnowledgeFile)) is None
        assert list(await session.scalars(select(BackgroundJobRecord.id))) == ["busy"]
    assert await object_metadata(client, bucket, "kb-test/original/") == []
    assert await client.adownload_file(bucket, staged.upload.object_name) == b"source"
    imports.dispatch_job.assert_not_awaited()


async def test_invalid_first_digest_never_deletes_unattempted_objects(database, object_storage, monkeypatch):
    """首份文件摘要不符时，整批没有写 MinIO，不应发出远程删除。"""
    from yuxi.modules.knowledge.models import KnowledgeProjectionOutbox
    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document
    from yuxi.shared.errors import InvalidInputError

    client = object_storage
    monkeypatch.setattr(imports, "get_minio_client", lambda: client)
    staged = await stage_document(kb_id="kb-test", filename="first.txt", content=b"first")
    source = f"minio://{staged.upload.bucket_name}/{staged.upload.object_name}"
    items = [source, *(f"{source}.{i}.txt" for i in range(499))]
    deletes = []

    async def record_delete(bucket, key):
        deletes.append(key)

    monkeypatch.setattr(client, "adelete_file", record_delete)
    with pytest.raises(InvalidInputError, match="指纹"):
        await imports.register_import(
            kb_id="kb-test", items=items, params={"content_hashes": dict.fromkeys(items, "invalid")}, operator_id="operator"
        )
    assert len(deletes) == 0
    async with database() as session:
        assert await session.scalar(select(KnowledgeProjectionOutbox)) is None


async def test_offline_cleanup_keeps_original_from_retry(database, object_storage, monkeypatch, capsys):
    """原件上传后失去响应，清理也断线。离线命令只列出失败副本，两个版本都保留。"""
    from yuxi.modules.knowledge import offline_cleanup
    from yuxi.modules.knowledge.models import KnowledgeProjectionOutbox
    from yuxi.modules.knowledge.services import imports
    from yuxi.modules.knowledge.services.uploads import stage_document

    client = object_storage
    monkeypatch.setattr(imports, "get_minio_client", lambda: client)
    staged = await stage_document(kb_id="kb-test", filename="first.txt", content=b"uploaded")
    bucket = staged.upload.bucket_name
    source = f"minio://{bucket}/{staged.upload.object_name}"
    params = {"content_hashes": {source: staged.content_hash}}
    args = dict(kb_id="kb-test", items=[source], params=params, operator_id="operator")
    upload = client.aupload_file

    async def lose_ack(**kwargs):
        await upload(**kwargs)
        raise ConnectionError("lost upload acknowledgement")

    async def unavailable(*args, **kwargs):
        raise ConnectionError("object storage offline")

    with monkeypatch.context() as broken:
        broken.setattr(client, "aupload_file", lose_ack)
        broken.setattr(type(client), "adelete_file", unavailable)
        with pytest.raises(ConnectionError, match="lost upload"):
            await imports.register_import(**args)
        async with database() as session:
            assert await session.scalar(select(KnowledgeProjectionOutbox)) is None
        assert len(await object_metadata(client, bucket, "kb-test/original/")) == 1
    accepted = await imports.register_import(**args)
    assert len(await object_metadata(client, bucket, "kb-test/original/")) == 2
    monkeypatch.setattr(offline_cleanup, "get_minio_client", lambda: client)
    monkeypatch.setattr(pg_manager, "close", AsyncMock())
    file_id = accepted["items"][0]["file_id"]
    capsys.readouterr()
    await offline_cleanup.main(["--kb-id", "kb-test"])
    output = capsys.readouterr().out
    assert output.count(f"{bucket}/kb-test/original/") == 1 and file_id not in output
    assert len(await object_metadata(client, bucket, "kb-test/original/")) == 2
    assert await client.adownload_file(bucket, f"kb-test/original/{file_id}/source.txt") == b"uploaded"
    assert await client.adownload_file(bucket, staged.upload.object_name) == b"uploaded"


async def test_offline_cleanup_only_lists_unreferenced_generated_keys(database, object_storage, monkeypatch, capsys):
    """旧地址、撤销重试、图片、暂存及同名前缀的邻库均不属于清理范围。"""
    from yuxi.modules.knowledge import offline_cleanup

    client = object_storage
    monkeypatch.setattr(offline_cleanup, "get_minio_client", lambda: client)
    bucket = client.KB_BUCKETS["documents"]
    live, retry, legacy, busy = (f"file_{uuid4().hex}" for _ in range(4))
    markdown = f"kb-test/parsed/{live}/{uuid4().hex}/document.md"
    orphan = f"kb-test/parsed/{live}/{uuid4().hex}/document.md"
    foreign = f"kb-test/parsed/{live}/{uuid4().hex}/document.md"
    legacy_original = f"kb-test/original/{legacy}/source.txt"
    protected = {
        markdown,
        foreign,
        legacy_original,
        f"kb-test/original/{live}/source.txt",
        f"kb-test/parsed/{retry}/{uuid4().hex}/document.md",
        f"kb-test/parsed/{busy}/{uuid4().hex}/document.md",
        f"kb-test/parsed/{live}/document.md",
        f"kb-test/parsed/{live}/unknown/document.md",
        f"kb-test/kb-images/{live}/{uuid4().hex}/image.png",
        f"kb-test/upload/{uuid4().hex}/source.txt",
        f"kb-test-other/original/file_{uuid4().hex}/source.txt",
        f"kb-test/original/file_{uuid4().hex}/source.unknown",
        "kb-test/original/unknown/source.txt",
    }
    for key in protected | {orphan}:
        await client.aupload_file(bucket, key, b"object")
    async with database.begin() as session:
        session.add(KnowledgeBase(kb_id="kb-test-other", name="other", kb_type="milvus"))
        await session.flush()
        session.add(
            KnowledgeFile(kb_id="kb-test-other", file_id="foreign", filename="foreign.txt", markdown_file=f"minio://{bucket}/{foreign}")
        )
        session.add(
            KnowledgeFile(
                kb_id="kb-test",
                file_id=live,
                filename="live.txt",
                path=f"minio://{bucket}/kb-test/original/{live}/source.txt",
                minio_url=f"minio://{bucket}/{legacy_original}",
                markdown_file=f"https://example.test/{bucket}/{markdown}?v=1",
            )
        )
        session.add(KnowledgeFile(kb_id="kb-test", file_id=retry, filename="retry.txt", projection_status="save_markdown"))
        session.add(KnowledgeFile(kb_id="kb-test", file_id=busy, filename="busy.txt", status="parsing"))
    capsys.readouterr()
    assert await offline_cleanup.check_objects("kb-test") == 1
    assert capsys.readouterr().out.strip() == f"{bucket}/{orphan}"
    assert {obj["object_name"] for obj in await object_metadata(client, bucket)} == protected | {orphan}


async def test_offline_cleanup_requires_explicit_scope_and_stopped_writers(database, object_storage, monkeypatch):
    """离线命令不接受删除参数，只检查指定的空闲库。"""
    from yuxi.modules.knowledge import offline_cleanup
    from yuxi.shared.errors import StateConflictError

    client = object_storage
    monkeypatch.setattr(offline_cleanup, "get_minio_client", lambda: client)
    bucket = client.KB_BUCKETS["documents"]
    key = f"kb-test/original/file_{uuid4().hex}/source.txt"
    await client.aupload_file(bucket, key, b"object")
    for args in (
        [],
        ["--kb-id", "kb-test", "--delete"],
        ["--kb-id", "kb-test", "--delete", "--confirm-offline"],
        ["--kb-id", "other", "--kb-id", "kb-test"],
    ):
        with pytest.raises(SystemExit) as exc:
            await offline_cleanup.main(args)
        assert exc.value.code == 2
    for kb_id in ("", "..", "kb-test/original", "missing"):
        with pytest.raises(ValueError):
            await offline_cleanup.check_objects(kb_id)
    async with database.begin() as session:
        session.add(BackgroundJobRecord(id="busy", name="parse", type="knowledge_parse", payload={"kb_id": "kb-test"}))
    with pytest.raises(StateConflictError):
        await offline_cleanup.check_objects("kb-test")
    assert await client.adownload_file(bucket, key) == b"object"


async def test_prefix_cleanup_retries_partial_deletion_and_keeps_neighbor(object_storage, monkeypatch):
    """SDK 可在请求成功后逐项返回错误。重试只处理剩余对象，保留同名前缀的其他库。"""
    from minio.deleteobjects import DeleteError

    from yuxi.infrastructure.minio.client import StorageError

    bucket = object_storage.KB_BUCKETS["documents"]
    for key in ("kb/a", "kb/b", "kb-other/a"):
        await object_storage.aupload_file(bucket, key, b"source")
    remove = object_storage.client.remove_objects

    def partially_denied(bucket_name, objects):
        yield from remove(bucket_name, (obj for obj in objects if obj.name != "kb/b"))
        yield DeleteError("AccessDenied", "denied", "kb/b", None)

    with monkeypatch.context() as denied:
        denied.setattr(object_storage.client, "remove_objects", partially_denied)
        with pytest.raises(StorageError, match="AccessDenied"):
            await object_storage.adelete_objects_by_prefix(bucket, "kb/")
    assert await object_storage.astat_file(bucket, "kb/a") is None
    assert await object_storage.adownload_file(bucket, "kb/b") == b"source"
    assert await object_storage.adelete_objects_by_prefix(bucket, "kb/") == 1
    assert await object_storage.adelete_objects_by_prefix(bucket, "kb/") == 0
    assert await object_storage.adownload_file(bucket, "kb-other/a") == b"source"
