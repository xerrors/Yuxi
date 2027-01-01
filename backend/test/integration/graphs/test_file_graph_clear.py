"""全库图谱发布、文件图谱撤销与投影回收的对外契约。"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from pymilvus import Collection
from sqlalchemy import select, update

from test.integration.support.module_audit import serve_http
from test.integration.support.postgres_schema import isolated_schema
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.knowledge import graphs, management
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.redis import close_async_redis_client
from yuxi.migrations.schema import create_business_tables, create_knowledge_tables
from yuxi.modules.background_jobs.repository import BackgroundJobRepository
from yuxi.modules.identity.models import User
from yuxi.modules.knowledge.graphs import milvus_graph_vector_store as vector_store
from yuxi.modules.knowledge.graphs import service as graph_service
from yuxi.modules.knowledge.graphs.extractors import GraphExtractorFactory, normalize_extraction_result
from yuxi.modules.knowledge.graphs.graph_utils import graph_entity_collection_name, graph_triple_collection_name
from yuxi.modules.knowledge.graphs.service import KnowledgeGraphService
from yuxi.modules.knowledge.models import KnowledgeBase, KnowledgeChunk, KnowledgeFile, KnowledgeGraphEntity, KnowledgeGraphTriple
from yuxi.modules.knowledge.repositories.graphs import KnowledgeGraphRepository
from yuxi.modules.knowledge.services import background_jobs, graph_build, job_submission
from yuxi.modules.knowledge.services.projection_cleanup import process_knowledge_projections
from yuxi.shared.errors import DomainError, StateConflictError
from yuxi.workers.background_jobs import process_background_job

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.fixture
async def graph_data(monkeypatch):
    """两份文件共享实体，分块都有可复用的抽取结果。"""
    async with isolated_schema("pytest_graph") as (kb_id, _, manager):
        await create_knowledge_tables(manager)
        await create_business_tables(manager)
        monkeypatch.setattr(pg_manager, "get_async_session_context", manager.get_async_session_context)
        monkeypatch.setattr(job_submission, "dispatch_job", AsyncMock())

        async def embed(texts):
            return [[0.6, 0.8] for _ in texts]

        info = SimpleNamespace(model_type="embedding", model_id="test", dimension=2)
        monkeypatch.setattr(vector_store.model_cache, "get_model_info", lambda _: info)
        monkeypatch.setattr(vector_store, "get_embedding_function", lambda _: embed)
        service = KnowledgeGraphService(kb_id=kb_id)
        vectors = await service.get_graph_vector_store()

        def contents(collection_name):
            collection = Collection(collection_name(kb_id), using=vectors.connection_alias)
            collection.load()
            records = collection.query(expr='id != ""', output_fields=["content"], consistency_level="Strong")
            return {row["content"] for row in records}

        extractor = SimpleNamespace(extractor_type="llm", extract=AsyncMock(return_value={"entities": [{"text": "New"}], "relations": []}))
        monkeypatch.setattr(GraphExtractorFactory, "create", lambda *_: extractor)
        async with manager.AsyncSession.begin() as session:
            session.add(User(uid="editor", username="editor", role="superadmin", password_hash="fixture"))
            session.add(
                KnowledgeBase(
                    kb_id=kb_id,
                    name=kb_id,
                    kb_type="milvus",
                    embedding_model_spec="test:embedding",
                    additional_params={"graph_build_config": {"locked": True, "extractor_type": "llm"}},
                )
            )
            await session.flush()
            for file_id in ("a", "b"):
                session.add(KnowledgeFile(file_id=file_id, kb_id=kb_id, filename=file_id, status="indexed", active_generation=1))
                await session.flush()
                payload = normalize_extraction_result(
                    {
                        "entities": [{"text": "Shared", "attributes": [{"text": f"from-{file_id}"}]}, {"text": f"Only {file_id}"}],
                        "relations": [{"source": "Shared", "target": f"Only {file_id}", "text": file_id}],
                    },
                    "llm",
                )
                session.add(
                    KnowledgeChunk(
                        chunk_id=f"c{file_id}",
                        kb_id=kb_id,
                        file_id=file_id,
                        generation=1,
                        chunk_index=0,
                        content=f"body-{file_id}",
                        extraction_result=payload,
                        graph_extraction_details={"status": "succeeded", "attempt_count": 1},
                    )
                )
        try:
            job = await graph_build.start_graph_build(kb_id, operator_id="editor")
            await process_background_job({}, job.id)
            assert (await BackgroundJobRepository().get_by_id(job.id)).status == "success"
            yield SimpleNamespace(service=service, kb_id=kb_id, sessions=manager.AsyncSession, contents=contents, extractor=extractor)
        finally:
            await close_async_redis_client()
            await service.delete_graph(kb_id)


@pytest.mark.parametrize(("action", "generation"), [("build", 1), ("clear_file", 2)])
async def test_outdated_file_jobs_leave_snapshot_untouched(graph_data, action, generation):
    """旧版单文件构建或文件版本不符的清除任务都不能修改现有图谱。"""
    kb_id = graph_data.kb_id
    job = await job_submission.submit_knowledge_job(
        name="旧版文件图谱",
        job_type=graph_service.GRAPH_TASK_TYPE,
        payload={"kb_id": kb_id, "operator_id": "editor", "action": action, "file_id": "a", "generation": generation},
    )
    await process_background_job({}, job.id)
    assert (await BackgroundJobRepository().get_by_id(job.id)).status == "failed"
    assert (await graph_data.service.get_status(kb_id))["graph_status"] == "ready"
    assert (await graph_data.service.chunk_repo.get_by_chunk_id("ca")).extraction_result


async def test_build_covers_all_new_files_and_keeps_existing_graph(graph_data):
    """补建期间不能清图。全库补建只抽取两个新文件，按文件查看仍只显示该文件的实体。"""
    kb_id, service = graph_data.kb_id, graph_data.service
    async with graph_data.sessions.begin() as session:
        for file_id in ("c", "d"):
            session.add(KnowledgeFile(file_id=file_id, kb_id=kb_id, filename=file_id, status="indexed", active_generation=1))
            await session.flush()
            session.add(KnowledgeChunk(chunk_id=f"c{file_id}", kb_id=kb_id, file_id=file_id, generation=1, chunk_index=0, content=file_id))

    started, release = asyncio.Event(), asyncio.Event()

    async def extract(content):
        started.set()
        await release.wait()
        return {"entities": [{"text": "Shared"}, {"text": f"Only {content}"}], "relations": []}

    graph_data.extractor.extract.side_effect = extract
    job = await graph_build.start_graph_build(kb_id, operator_id="editor")
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(process_background_job({}, job.id))
        await started.wait()
        assert (await service.get_status(kb_id))["graph_status"] == "stale"
        assert not await process_knowledge_projections()
        release.set()
    job = await BackgroundJobRepository().get_by_id(job.id)
    assert job.status == "success" and job.result["success"] == 2
    assert sorted(call.args[0] for call in graph_data.extractor.extract.await_args_list) == ["c", "d"]
    assert await process_knowledge_projections()
    assert (await service.get_status(kb_id))["indexed_chunks"] == 4
    assert await asyncio.to_thread(graph_data.contents, graph_entity_collection_name) == {"shared", "only a", "only b", "only c", "only d"}
    subgraph = await service.query_nodes(kb_id=kb_id, file_id="a", exclude_chunk=True)
    assert {node["name"].lower() for node in subgraph["nodes"]} == {"shared", "only a"}
    assert len(subgraph["edges"]) == 1


async def test_reconcile_failed_vectors_for_whole_library(graph_data):
    """修复涉及多个文件的失败向量，保留原来的抽取结果和图结构。"""
    kb_id = graph_data.kb_id
    async with graph_data.sessions.begin() as session:
        for model in (KnowledgeGraphEntity, KnowledgeGraphTriple):
            await session.execute(update(model).values(vector_status="failed", vector_attempt_count=3))
        await session.execute(update(KnowledgeChunk).values(graph_indexed=False))
    job = await graph_build.reconcile_graph_build(kb_id, mode="failed", operator_id="editor")
    await process_background_job({}, job.id)
    assert (await BackgroundJobRepository().get_by_id(job.id)).status == "success"
    status = await graph_data.service.get_status(kb_id)
    assert status["indexed_chunks"] == 2 and status["vector_counts"]["indexed"] == 5
    graph_data.extractor.extract.assert_not_awaited()


async def test_clear_pauses_graph_until_full_rebuild(graph_data):
    """旧图尚在时不能被查询。重建只抽取被清除的文件，迟到的清理也不能删掉新图。"""
    service, kb_id = graph_data.service, graph_data.kb_id
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(graphs.graph, prefix="/api")
    app.include_router(management.knowledge, prefix="/api")
    app.dependency_overrides[management.get_admin_user] = lambda: SimpleNamespace(uid="editor", role="superadmin")
    path = f"/api/knowledge/knowledge-bases/{kb_id}/graph-build"
    async with serve_http(app) as client:
        for action in ("index", "reset", "reconcile"):
            assert (await client.post(f"{path}/{action}", json={"file_id": "a"})).status_code == 400
            assert (await client.post(f"{path}/{action}?file_id=a")).status_code == 400
        for key, value in (("clear_config", "false"), ("clear_extraction_result", 1), ("file_ids", ["a"])):
            assert (await client.post(f"{path}/reset", json={key: value})).status_code == 400
        assert (await client.post(f"{path}/reconcile", json={"mode": ["failed"]})).status_code == 400
        assert (await service.get_status(kb_id))["graph_status"] == "ready"
        assert (await client.get(f"{path}/files/a/status")).status_code == 404
        response = await client.post(f"{path}/files/b/clear")
        assert response.status_code == 200
        await process_background_job({}, response.json()["job_id"])
        assert "only b" in await asyncio.to_thread(graph_data.contents, graph_entity_collection_name)
        assert (await service.chunk_repo.get_by_chunk_id("ca")).extraction_result
        chunk = await service.chunk_repo.get_by_chunk_id("cb")
        assert chunk.content == "body-b" and chunk.extraction_result is None and not chunk.graph_indexed
        status = (await client.get(f"{path}/status")).json()
        assert status["graph_status"] == "stale" and status["pending_chunks"] == status["total_chunks"] == 2
        assert status["entity_count"] == status["relationship_count"] == status["indexed_chunks"] == 0
        assert await service.chunk_repo.count_graph_indexed_by_kb_id(kb_id) == 0
        for endpoint, extra in (("subgraph", {}), ("subgraph", {"file_id": "a"}), ("stats", {}), ("labels", {})):
            response = await client.get(f"/api/graph/{endpoint}", params={"kb_id": kb_id, **extra})
            assert response.status_code == 409 and "全库" in response.json()["detail"]
        assert (await client.post(f"{path}/reconcile", json={"mode": "all_vectors"})).status_code == 409
        response = await client.post(f"{path}/index", json={})
        assert response.status_code == 200
        await process_background_job({}, response.json()["job_id"])
        await process_knowledge_projections()
        assert (await client.get(f"{path}/status")).json()["graph_status"] == "ready"
        assert await asyncio.to_thread(graph_data.contents, graph_entity_collection_name) == {"shared", "only a", "new"}
        assert await asyncio.to_thread(graph_data.contents, graph_triple_collection_name) == {"shared → RELATED_TO → only a"}
        graph_data.extractor.extract.assert_awaited_once_with("body-b")
        result = await service.query_nodes(kb_id, exclude_chunk=True)
        assert {node["name"] for node in result["nodes"]} == {"Shared", "Only a", "New"}
        assert len(result["edges"]) == 1
        async with graph_data.sessions() as session:
            assert (await service.graph_repo.graph_counts(session, kb_id))[:2] == (3, 1)


@pytest.mark.parametrize("interruption", ["extract", "short_batch", "cancel", "revoke", "deleted"])
async def test_incomplete_rebuild_never_publishes(graph_data, monkeypatch, interruption):
    """抽取失败、向量缺失、提交前取消或撤权都不能发布图谱。"""
    data = graph_data
    job = await graph_build.clear_file_graph(data.kb_id, "b", operator_id="editor")
    await process_background_job({}, job.id)
    if interruption == "extract":
        monkeypatch.setattr(graph_service, "GRAPH_EXTRACTION_MAX_ATTEMPTS", 1)
        data.extractor.extract.side_effect = ValueError("extraction unavailable")
    elif interruption == "short_batch":
        monkeypatch.setattr(KnowledgeGraphRepository, "VECTOR_MAX_ATTEMPTS", 1)
        monkeypatch.setattr(Collection, "upsert", lambda *_: SimpleNamespace(upsert_count=0))
    else:
        execute = background_jobs.run_knowledge_graph

        async def interrupt(context):
            result = await execute(context)
            if interruption == "cancel":
                await BackgroundJobRepository().request_cancel(context.job_id)
            else:
                async with data.sessions.begin() as session:
                    change = {"role": "user"} if interruption == "revoke" else {"is_deleted": 1}
                    await session.execute(update(User).values(**change))
            return result

        monkeypatch.setattr(background_jobs, "run_knowledge_graph", interrupt)
    job = await graph_build.start_graph_build(data.kb_id, operator_id="editor")
    await process_background_job({}, job.id)
    job = await BackgroundJobRepository().get_by_id(job.id)
    assert job.status == ("cancelled" if interruption == "cancel" else "failed")
    if interruption == "revoke":
        assert "管理权" in job.to_observation_dict()["error"]
    elif interruption == "deleted":
        assert "账号已失效" in job.to_observation_dict()["error"]
    async with data.sessions() as session:
        assert await session.scalar(select(KnowledgeBase.graph_status)) == "stale"
    assert (await KnowledgeGraphService().get_status(data.kb_id))["indexed_chunks"] == 0


async def test_cancelled_clear_keeps_snapshot_and_extraction(graph_data, monkeypatch):
    """清图在作业结束前收到取消请求，快照和抽取应一起保留。"""
    execute = background_jobs.run_knowledge_graph

    async def cancel_before_commit(context):
        result = await execute(context)
        await BackgroundJobRepository().request_cancel(context.job_id)
        return result

    monkeypatch.setattr(background_jobs, "run_knowledge_graph", cancel_before_commit)
    job = await graph_build.clear_file_graph(graph_data.kb_id, "b", operator_id="editor")
    await process_background_job({}, job.id)
    assert (await BackgroundJobRepository().get_by_id(job.id)).status == "cancelled"
    assert (await graph_data.service.get_status(graph_data.kb_id))["graph_status"] == "ready"
    assert (await graph_data.service.chunk_repo.get_by_chunk_id("cb")).extraction_result


async def test_reset_conflict_keeps_published_graph(graph_data, monkeypatch):
    """重置等待配置锁时另一任务抢先登记。拒绝重置不能撤销旧图或抽取结果。"""
    kb_id, service = graph_data.kb_id, graph_data.service

    @asynccontextmanager
    async def submit_before_reset(_):
        await graph_build.clear_file_graph(kb_id, "a", operator_id="editor")
        yield

    monkeypatch.setattr(graph_service, "kb_config_cache_lock", submit_before_reset)
    with pytest.raises(StateConflictError):
        await service.reset(kb_id, operator_id="editor", clear_config=True, clear_extraction_result=True)
    status = await service.get_status(kb_id)
    assert status["graph_status"] == "ready" and status["locked"]
    assert status["indexed_chunks"] == status["structured_chunks"] == 2
    assert status["entity_count"] == 3 and status["relationship_count"] == 2
    assert status["vector_counts"]["indexed"] == 5
    assert (await service.chunk_repo.get_by_chunk_id("ca")).extraction_result
    assert len((await service.query_nodes(kb_id, exclude_chunk=True))["nodes"]) == 3


async def test_reset_during_status_read_then_reconfigure_and_rebuild(graph_data):
    """状态查询等作业信息时完成重置，不能向调用方拼出仍可读的旧图。"""
    kb_id, service = graph_data.kb_id, graph_data.service

    async def reset_during_lookup(**_):
        result = await service.reset(kb_id, operator_id="editor", clear_config=True, clear_extraction_result=True)
        assert result["reset_chunks"] == 2

    status = await service.get_status(kb_id, job_tracker=SimpleNamespace(find_job_by_payload=reset_during_lookup))
    assert status["graph_status"] == "stale" and not status["configured"]
    assert status["pending_chunks"] == status["extraction_counts"]["pending"] == 2
    assert status["indexed_chunks"] == status["structured_chunks"] == status["entity_count"] == status["relationship_count"] == 0
    assert not any(status["vector_counts"].values())
    # 重置不依赖外部清理。旧向量还在，重建必须先清图再发布。
    assert "only a" in await asyncio.to_thread(graph_data.contents, graph_entity_collection_name)
    await service.configure(kb_id, "llm", {}, "editor")
    job = await graph_build.start_graph_build(kb_id, operator_id="editor")
    await process_background_job({}, job.id)
    assert (await service.get_status(kb_id))["graph_status"] == "ready"
    assert graph_data.extractor.extract.await_count == 2
    assert await asyncio.to_thread(graph_data.contents, graph_entity_collection_name) == {"new"}
    assert {node["name"] for node in (await service.query_nodes(kb_id, exclude_chunk=True))["nodes"]} == {"New"}
