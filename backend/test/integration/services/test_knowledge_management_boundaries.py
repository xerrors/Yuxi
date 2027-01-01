"""管理入口以真实 HTTP、权限依赖和 PostgreSQL 验证领域服务边界。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, select

from test.integration.support.module_audit import serve_http
from test.integration.support.postgres_schema import isolated_schema
from yuxi.api.dependencies.auth import get_admin_user, get_required_user
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.knowledge import management as router
from yuxi.api.routers.workspace.workspace import workspace_knowledge
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.redis import close_async_redis_client
from yuxi.migrations.schema import create_business_tables, create_knowledge_tables
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.identity.models import User
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeChunk, KnowledgeFile, KnowledgeProjectionOutbox
from yuxi.modules.knowledge.repositories.bases import KnowledgeBaseRepository
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.services import statistics
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def management_http(monkeypatch):
    """身份由 fixture 提供，权限、类型、事务与 HTTP 响应均走真实实现。"""
    async with isolated_schema("pytest_kb_management") as (schema, _, manager):
        await create_knowledge_tables(manager)
        await create_business_tables(manager)
        sessions = manager.AsyncSession

        @asynccontextmanager
        async def transaction():
            """保留生产 repository 的提交边界。"""
            async with sessions() as session, session.begin():
                yield session

        monkeypatch.setattr(pg_manager, "get_async_session_context", transaction)
        user = User(uid="owner", username="owner", password_hash="fixture", role="admin")
        async with sessions.begin() as session:
            session.add(user)
            session.add(User(uid="reader", username="reader", password_hash="fixture", role="admin"))
            session.add(
                KnowledgeBase(
                    kb_id=schema,
                    name="Original",
                    kb_type="milvus",
                    created_by="owner",
                    share_config={
                        "version": 2,
                        "read_scope": {"access_level": "global", "department_ids": [], "user_uids": []},
                        "manage_scope": None,
                    },
                )
            )
        app = FastAPI()
        app.include_router(router.knowledge, prefix="/api")
        app.include_router(workspace_knowledge, prefix="/api")
        app.add_exception_handler(DomainError, domain_error_handler)
        app.dependency_overrides[get_admin_user] = lambda: user
        app.dependency_overrides[get_required_user] = lambda: user
        try:
            async with serve_http(app) as client:
                yield client, sessions, user, schema
        finally:
            await close_async_redis_client()


async def test_management_metadata_create_update_visible_list_and_delete(management_http, monkeypatch):
    """创建更新与软删除的响应来自持久行，权限列表保留读者的管理拒绝边界。"""
    client, sessions, user, kb_id = management_http
    monkeypatch.setattr(
        "yuxi.modules.models.providers.cache.model_cache.get_model_info", lambda _spec: SimpleNamespace(model_type="embedding")
    )
    monkeypatch.setattr("yuxi.modules.models.providers.cache.model_cache.get_all_specs", lambda _kind: [])
    response = await client.post(
        "/api/knowledge/knowledge-bases",
        json={
            "name": "Created",
            "description": "description",
            "embedding_model_spec": "fixture:embedding",
            "share_config": {
                "version": 2,
                "read_scope": {"access_level": "user", "user_uids": ["reader"], "department_ids": []},
                "manage_scope": None,
            },
        },
    )
    assert response.status_code == 200, response.text
    created_id = response.json()["kb_id"]
    async with sessions() as session:
        record = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == created_id))
        assert record.name == "Created" and record.created_by == "owner"
        assert record.share_config["read_scope"]["user_uids"] == ["owner", "reader"]
    conflict = await client.post(
        "/api/knowledge/knowledge-bases", json={"name": "Created", "description": "other", "embedding_model_spec": "fixture:embedding"}
    )
    assert conflict.status_code == 409
    updated = await client.put(f"/api/knowledge/knowledge-bases/{created_id}", json={"name": "Renamed", "description": "updated"})
    assert updated.status_code == 200 and updated.json()["knowledge_base"]["name"] == "Renamed", updated.text
    user.uid = "reader"
    listed = await client.get("/api/knowledge/knowledge-bases")
    assert listed.status_code == 200, listed.text
    item = next(item for item in listed.json()["knowledge_bases"] if item["kb_id"] == created_id)
    assert item["name"] == "Renamed" and item["effective_permission"] == "read"
    denied = await client.put(f"/api/knowledge/knowledge-bases/{created_id}", json={"name": "Stolen", "description": "x"})
    assert denied.status_code == 403
    user.uid = "owner"
    async with sessions.begin() as session:
        session.add_all(KnowledgeFile(kb_id=created_id, file_id=f"f{i}", filename=f"{i}.md") for i in range(5))
    deleted = await client.delete(f"/api/knowledge/knowledge-bases/{created_id}")
    assert deleted.status_code == 200, deleted.text
    missing = await client.get(f"/api/knowledge/knowledge-bases/{created_id}")
    assert missing.status_code == 404
    async with sessions() as session:
        record = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == created_id))
        assert record.name == "Renamed" and record.deleted_at is not None
        events = list(await session.scalars(select(KnowledgeProjectionOutbox).where(KnowledgeProjectionOutbox.kb_id == created_id)))
        assert len(events) == 1 and events[0].operation == "knowledge_base_deleted" and events[0].status == "pending"
        rows = list(await session.scalars(select(KnowledgeFile).where(KnowledgeFile.kb_id == created_id)))
        assert len(rows) == 5 and all(row.deleted_at is not None and row.status == "deleted" for row in rows)


async def test_deleted_owner_loses_knowledge_access_after_authentication(management_http):
    """入口取到身份后发生注销，列表复查和工作区文件入口都不能沿用原权限。"""
    client, sessions, user, kb_id = management_http
    async with sessions.begin() as session:
        (await session.get(User, user.id)).is_deleted = 1

    listed = await client.get("/api/knowledge/knowledge-bases")
    assert listed.status_code == 200
    assert listed.json()["knowledge_bases"] == []

    for action in ("tree", "file", "download"):
        response = await client.get(f"/api/workspace/knowledge/{action}", params={"kb_id": kb_id, "file_id": "unknown"})
        assert response.status_code == 403


async def test_missing_workspace_library_stays_hidden_from_non_owners(management_http):
    """普通用户不能用缺失资源的响应探测库名，超级管理员可以识别不存在的库。"""
    client, sessions, user, _ = management_http
    for role, expected in (("admin", 403), ("superadmin", 404)):
        async with sessions.begin() as session:
            (await session.get(User, user.id)).role = role
        for action in ("tree", "file", "download"):
            response = await client.get(f"/api/workspace/knowledge/{action}", params={"kb_id": "missing", "file_id": "unknown"})
            assert response.status_code == expected


async def test_directory_list_search_and_cross_library_rejection(management_http):
    """目录身份在改名移动后稳定；分页、搜索和跨库拒绝可由真实行独立确认。"""
    client, sessions, user, kb_id = management_http
    base = f"/api/knowledge/knowledge-bases/{kb_id}"
    created = await client.post(base + "/folders", json={"folder_name": "Reports"})
    assert created.status_code == 200, created.text
    folder = created.json()["file_id"]
    renamed = await client.put(base + f"/folders/{folder}/rename", json={"folder_name": "资料"})
    assert renamed.status_code == 200 and renamed.json()["file_id"] == folder
    async with sessions.begin() as session:
        session.add(KnowledgeFile(file_id="report", kb_id=kb_id, filename="Report.md", status="indexed", created_by="owner"))
        session.add(KnowledgeFile(file_id="draft", kb_id=kb_id, filename="Draft.md", status="uploaded", created_by="owner"))
    moved = await client.put(base + "/documents/report/move", json={"new_parent_id": folder})
    assert moved.status_code == 200 and moved.json()["parent_id"] == folder
    with (
        patch.object(KnowledgeFileRepository, "get_kb_file_stats", wraps=KnowledgeFileRepository().get_kb_file_stats) as stats,
        patch.object(KnowledgeBaseRepository, "get_by_kb_id", wraps=KnowledgeBaseRepository().get_by_kb_id) as library,
    ):
        listed = await client.get(base + "/documents", params={"parent_id": folder, "status": "indexed", "page_size": 1})
        library.assert_awaited_once_with(kb_id)
        library.reset_mock()
        found = await client.get(base + "/documents/search", params={"query": " REPORT "})
        library.assert_awaited_once_with(kb_id)
    # 只有列表返回全库统计。鉴权、能力检查和搜索不应各自扫描文件表。
    stats.assert_awaited_once_with(kb_id)
    assert listed.status_code == 200, listed.text
    assert listed.json()["stats"]["file_count"] == 2
    assert listed.json()["stats"]["pending_parse_count"] == 1
    assert [item["file_id"] for item in listed.json()["items"]] == ["report"]
    assert listed.json()["total"] == 1 and not listed.json()["has_more"]
    assert found.status_code == 200, found.text
    assert [(item["file_id"], item["parent_id"]) for item in found.json()["files"]] == [("report", folder)]
    async with sessions.begin() as session:
        session.add(KnowledgeBase(kb_id="foreign-kb", name="Foreign", kb_type="milvus"))
        await session.flush()
        session.add(KnowledgeFile(file_id="foreign-folder", kb_id="foreign-kb", filename="Other", is_folder=True))
    rejected = await client.put(base + "/documents/report/move", json={"new_parent_id": "foreign-folder"})
    assert rejected.status_code == 404, rejected.text
    foreign_listing = await client.get(base + "/documents", params={"parent_id": "foreign-folder"})
    assert foreign_listing.status_code == 400
    duplicate = await client.post(base + "/folders", json={"folder_name": "资料"})
    assert duplicate.status_code == 409
    cycle = await client.put(base + f"/documents/{folder}/move", json={"new_parent_id": folder})
    assert cycle.status_code == 400
    async with sessions() as session:
        report = await session.scalar(select(KnowledgeFile).where(KnowledgeFile.file_id == "report"))
        assert report.parent_id == folder
        assert (
            await session.scalar(
                select(func.count()).select_from(KnowledgeFile).where(KnowledgeFile.kb_id == kb_id, KnowledgeFile.is_folder.is_(True))
            )
            == 1
        )
        kb = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
        assert kb.additional_params["stats"]["folder_count"] == 1


async def test_markdown_revision_includes_published_index_state(management_http, monkeypatch):
    """入库发布前后正文不变，修订号和清除索引提示须一起更新。"""
    client, sessions, _, kb_id = management_http
    url = f"/api/knowledge/knowledge-bases/{kb_id}/documents/report/markdown"
    monkeypatch.setattr("yuxi.modules.knowledge.services.documents.read_markdown_from_minio", AsyncMock(return_value="周报"))
    async with sessions.begin() as session:
        session.add(KnowledgeFile(file_id="report", kb_id=kb_id, filename="周报.md", status="parsed", markdown_file="report.md"))
        await session.flush()
        session.add(KnowledgeChunk(kb_id=kb_id, file_id="report", chunk_id="new", chunk_index=0, generation=2, content="周报"))

    before = await client.get(url)
    assert before.status_code == 200, before.text
    assert before.json()["has_active_chunks"] is False
    async with sessions.begin() as session:
        file = await session.scalar(select(KnowledgeFile).where(KnowledgeFile.file_id == "report"))
        file.generation = file.active_generation = 2
        file.status = "indexed"

    after = await client.get(url)
    assert after.status_code == 200, after.text
    assert after.json()["has_active_chunks"] is True
    assert after.json()["revision"] != before.json()["revision"]


async def test_document_reads_recheck_sharing_before_disclosing_capabilities(management_http):
    """撤权后立即拒绝读者，只有获授权者能看到不支持文档的原因。"""
    client, sessions, user, kb_id = management_http
    url = f"/api/knowledge/knowledge-bases/{kb_id}/documents"
    user.uid = "reader"
    assert (await client.get(url)).status_code == 200
    async with sessions.begin() as db:
        kb = await db.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
        kb.share_config = {"version": 2, "read_scope": None, "manage_scope": None}
        kb.kb_type = "dify"
    assert (await client.get(url)).status_code == 403
    user.uid = "owner"
    assert (await client.get(url, params={"page": 0})).status_code == 422
    assert (await client.get(url + "/exists")).status_code == 422
    unsupported = await client.get(url)
    assert unsupported.status_code == 400 and "不支持文档查看" in unsupported.json()["detail"]


@pytest.mark.parametrize("rejection", ["permission", "read_only", "stats_failure"])
async def test_folder_failure_reports_only_committed_facts(management_http, monkeypatch, rejection):
    """权限和类型拒绝无新节点；已提交创建后的统计失败不伪装成功或回滚。"""
    client, sessions, user, kb_id = management_http
    if rejection == "permission":
        user.uid = "reader"
    elif rejection == "read_only":
        async with sessions.begin() as session:
            kb = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
            kb.kb_type = "dify"
            kb.additional_params = {"dify_api_url": "https://example.test/v1", "dify_token": "fixture", "dify_dataset_id": "fixture"}
    else:
        monkeypatch.setattr(statistics, "refresh_stats", AsyncMock(side_effect=RuntimeError("private diagnostic")))
    response = await client.post(f"/api/knowledge/knowledge-bases/{kb_id}/folders", json={"folder_name": "New"})
    assert response.status_code == {"permission": 403, "read_only": 400, "stats_failure": 500}[rejection], response.text
    assert "private diagnostic" not in response.text
    async with sessions() as session:
        rows = list(await session.scalars(select(KnowledgeFile).where(KnowledgeFile.kb_id == kb_id)))
        assert [row.filename for row in rows] == (["New"] if rejection == "stats_failure" else [])
        assert await session.scalar(select(func.count()).select_from(KnowledgeProjectionOutbox)) == 0


async def test_workspace_download_keeps_read_only_type_boundary(management_http, monkeypatch):
    """工作区下载保留原类型准入，不把限制扩展到内部正文读取函数。"""
    from yuxi.modules.knowledge.services import documents

    client, sessions, _user, kb_id = management_http
    async with sessions.begin() as session:
        kb = await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
        kb.kb_type = "dify"
        kb.additional_params = {"dify_api_url": "https://example.test/v1", "dify_token": "fixture", "dify_dataset_id": "fixture"}
    monkeypatch.setattr(documents, "get_file_download", AsyncMock(side_effect=AssertionError("unsupported type reached content reader")))
    response = await client.get("/api/workspace/knowledge/download", params={"kb_id": kb_id, "file_id": "remote-document"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Original 只支持检索，不支持文件下载"
    for action in ("tree", "file"):
        response = await client.get(f"/api/workspace/knowledge/{action}", params={"kb_id": kb_id, "file_id": "remote-document"})
        assert response.status_code == 501
        assert response.json()["detail"] == "Original 不支持文件浏览"


async def test_confirmed_selection_requires_one_directory_and_deletes_all_or_none(management_http):
    """两层目录有同名文件。目标移动或忙碌会阻止整批删除，祖先改名不影响确认。"""
    client, sessions, user, kb_id = management_http
    base = f"/api/knowledge/knowledge-bases/{kb_id}/documents"
    async with sessions.begin() as session:
        session.add(KnowledgeBase(kb_id="other", name="Other", kb_type="milvus"))
        session.add(KnowledgeFile(kb_id=kb_id, file_id="top", filename="上级", is_folder=True))
        await session.flush()
        session.add(KnowledgeFile(kb_id=kb_id, file_id="inner", filename="子目录", is_folder=True, parent_id="top"))
        await session.flush()
        session.add(KnowledgeFile(kb_id=kb_id, file_id="root", filename="同名.md"))
        session.add(KnowledgeFile(kb_id="other", file_id="foreign", filename="其他.md"))
        session.add(KnowledgeFile(kb_id=kb_id, file_id="a", filename="报告.md", parent_id="inner"))
        session.add(KnowledgeFile(kb_id=kb_id, file_id="b", filename="同名.md", parent_id="inner"))
    first = dict(file_id="a", filename="报告.md", parent_id="inner", is_folder=False)
    second = dict(file_id="b", filename="同名.md", parent_id="inner", is_folder=False)
    root = dict(second, file_id="root", parent_id=None)
    body = {"targets": [first, second]}
    # 旧客户端不能绕过目标核对，或用半成功语义删掉一批中的部分文件。
    assert (await client.request("DELETE", base + "/batch", json=["a", "missing"])).status_code == 422
    assert (await client.delete(base + "/a")).status_code == 405
    for invalid in ([root, second], [first, first]):
        assert (await client.request("DELETE", base + "/batch", json={"targets": invalid})).status_code == 422
    foreign = dict(root, file_id="foreign", filename="其他.md")
    for invalid in ([root, foreign], [dict(root, file_id="missing")]):
        assert (await client.request("DELETE", base + "/batch", json={"targets": invalid})).status_code == 409
    user.uid = "reader"
    assert (await client.request("DELETE", base + "/batch", json=body)).status_code == 403
    user.uid = "owner"

    async def change(key, **changes):
        async with sessions.begin() as session:
            node = await session.scalar(select(KnowledgeFile).where(KnowledgeFile.file_id == key))
            for field, value in changes.items():
                setattr(node, field, value)

    await change("b", parent_id="top")
    assert (await client.request("DELETE", base + "/batch", json=body)).status_code == 409
    await change("b", parent_id="inner", status="indexing")
    assert (await client.request("DELETE", base + "/batch", json=body)).status_code == 409
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(KnowledgeProjectionOutbox)) == 0
        assert await session.scalar(select(func.count()).select_from(KnowledgeFile).where(KnowledgeFile.deleted_at.is_not(None))) == 0
    await change("b", status="indexed")
    await change("top", filename="新名")
    result = await client.request("DELETE", base + "/batch", json=body)
    assert result.status_code == 200 and result.json()["deleted_count"] == 2
    assert (await client.request("DELETE", base + "/batch", json=body)).status_code == 409
    async with sessions() as session:
        assert set(await session.scalars(select(KnowledgeProjectionOutbox.aggregate_id))) == {"a", "b"}
        stats = (await session.scalar(select(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))).additional_params["stats"]
        assert stats["file_count"] == 1 and stats["folder_count"] == 2
        assert result.json()["stats"] == stats


async def test_confirmed_folder_deletes_subtree_only_when_idle(management_http):
    """目录的全部后代共用一次删除，活动文件和确认标签错误都要阻止提交。"""
    client, sessions, _, kb_id = management_http
    base = f"/api/knowledge/knowledge-bases/{kb_id}/documents"
    target = dict(file_id="dir", filename="资料", parent_id=None, is_folder=True)
    async with sessions.begin() as session:
        session.add(KnowledgeFile(kb_id=kb_id, **target))
        await session.flush()
        session.add(KnowledgeFile(kb_id=kb_id, file_id="child", filename="a", parent_id="dir", status="parsing"))
        session.add(KnowledgeFile(kb_id=kb_id, file_id="outside", filename="a"))
    body = {"targets": [target]}
    assert (await client.request("DELETE", base + "/batch", json=body)).status_code == 409
    async with sessions.begin() as session:
        (await session.scalar(select(KnowledgeFile).where(KnowledgeFile.file_id == "child"))).status = "parsed"
    for invalid in [dict(target, filename="其他"), dict(target, is_folder=False), dict(target, file_id="missing")]:
        assert (await client.request("DELETE", base + "/batch", json={"targets": [invalid]})).status_code == 409
    result = await client.request("DELETE", base + "/batch", json=body)
    assert result.status_code == 200 and result.json()["deleted_count"] == 1
    async with sessions() as session:
        assert set(await session.scalars(select(KnowledgeProjectionOutbox.aggregate_id))) == {"dir", "child"}
        assert list(await session.scalars(select(KnowledgeFile.file_id).where(KnowledgeFile.deleted_at.is_(None)))) == ["outside"]


async def test_pending_library_job_blocks_file_and_folder_deletion(management_http):
    """同库作业排队期间禁删文件及目录，其他库的作业不影响删除。"""
    client, sessions, _, kb_id = management_http
    base = f"/api/knowledge/knowledge-bases/{kb_id}/documents"
    target = dict(file_id="report", filename="报告.md", parent_id=None, is_folder=False)
    async with sessions.begin() as session:
        session.add(KnowledgeFile(kb_id=kb_id, **target))
        session.add(KnowledgeFile(kb_id=kb_id, file_id="folder", filename="资料", is_folder=True))
        session.add(BackgroundJobRecord(id="busy", name="graph", type="knowledge_graph_index", payload={"kb_id": kb_id}))

    assert (await client.request("DELETE", base + "/batch", json={"targets": [target]})).status_code == 409
    folder = dict(file_id="folder", filename="资料", parent_id=None, is_folder=True)
    assert (await client.request("DELETE", base + "/batch", json={"targets": [folder]})).status_code == 409
    async with sessions.begin() as session:
        assert await session.scalar(select(KnowledgeProjectionOutbox)) is None
        (await session.get(BackgroundJobRecord, "busy")).status = "success"
        session.add(BackgroundJobRecord(id="other", name="parse", type="knowledge_parse", payload={"kb_id": "other"}))

    for item in (target, folder):
        assert (await client.request("DELETE", base + "/batch", json={"targets": [item]})).status_code == 200
    async with sessions() as session:
        assert set(await session.scalars(select(KnowledgeProjectionOutbox.aggregate_id))) == {"report", "folder"}
