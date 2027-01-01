"""
Integration tests for evaluation router endpoints.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.background_jobs.service import job_tracker
from yuxi.modules.knowledge.evaluation.service import EvaluationService
from yuxi.modules.knowledge.models import EvaluationRun, KnowledgeBase
from yuxi.modules.knowledge.repositories.evaluation import EvaluationRepository

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _upload_test_dataset(test_client, admin_headers: dict[str, str], kb_id: str) -> tuple[str, str]:
    dataset_name = f"pytest_dataset_{uuid.uuid4().hex[:8]}"
    line = '{"query":"什么是单元测试？","gold_answer":"用于验证代码行为的自动化测试"}\n'

    response = await test_client.post(
        f"/api/evaluation/knowledge-bases/{kb_id}/datasets/upload",
        data={"name": dataset_name, "description": "pytest dataset for download"},
        files={"file": ("pytest_dataset.jsonl", line.encode("utf-8"), "application/x-ndjson")},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text

    payload = response.json()
    assert payload.get("message") == "success"
    dataset_id = payload.get("data", {}).get("dataset_id")
    assert dataset_id
    return dataset_id, line


async def test_download_dataset_requires_admin(test_client, standard_user):
    response = await test_client.get(
        "/api/evaluation/datasets/dataset_fake/download",
        headers=standard_user["headers"],
    )
    assert response.status_code == 403


async def test_admin_can_download_dataset(test_client, admin_headers, knowledge_base_resource):
    dataset_id, expected_line = await _upload_test_dataset(test_client, admin_headers, knowledge_base_resource["kb_id"])

    response = await test_client.get(
        f"/api/evaluation/datasets/{dataset_id}/download",
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert "application/x-ndjson" in response.headers.get("content-type", "")
    assert "attachment" in response.headers.get("content-disposition", "").lower()

    content = response.content.decode("utf-8")
    assert expected_line.strip() in content


async def test_download_dataset_not_found(test_client, admin_headers):
    response = await test_client.get(
        f"/api/evaluation/datasets/dataset_not_found_{uuid.uuid4().hex[:8]}/download",
        headers=admin_headers,
    )
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("foreign_run", [False, True], ids=["missing", "foreign"])
async def test_evaluation_results_reject_job_fallback(test_client, admin_headers, knowledge_base_resource, foreign_run, postgres_sessions):
    """缺失或跨库运行返回 404，同名作业不能代替评估结果。"""
    run_id = f"run_{uuid.uuid4().hex[:8]}"
    foreign_kb_id = f"pytest_visibility_{uuid.uuid4().hex}"
    try:
        async with postgres_sessions.begin() as session:
            session.add(
                BackgroundJobRecord(
                    id=run_id,
                    name="private background job",
                    type="rag_evaluation",
                    status="success",
                    message="private job result",
                )
            )
            if foreign_run:
                session.add(KnowledgeBase(kb_id=foreign_kb_id, name=foreign_kb_id, kb_type="milvus"))
                await session.flush()
                session.add(EvaluationRun(run_id=run_id, kb_id=foreign_kb_id, name="private run", status="completed"))

        response = await test_client.get(
            f"/api/evaluation/knowledge-bases/{knowledge_base_resource['kb_id']}/runs/{run_id}",
            headers=admin_headers,
        )
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": f"Run not found for {run_id}"}
    finally:
        async with postgres_sessions.begin() as session:
            await session.execute(delete(BackgroundJobRecord).where(BackgroundJobRecord.id == run_id))
            await session.execute(delete(KnowledgeBase).where(KnowledgeBase.kb_id == foreign_kb_id))


@pytest_asyncio.fixture
async def failed_dataset(knowledge_base_resource, job_connections):
    """两个恢复入口共用失败数据集。公开作业摘要不含 payload，清理时按库和数据集查找。"""
    kb_id = knowledge_base_resource["kb_id"]
    dataset_id = f"dataset_{uuid.uuid4().hex}"
    async with job_connections.get_async_session_context() as session:
        await EvaluationRepository.create_dataset_in_session(
            session,
            {
                "dataset_id": dataset_id,
                "kb_id": kb_id,
                "name": "Pytest Resume Dataset",
                "description": "for resume integration test",
                "item_count": 0,
                "has_gold_chunks": True,
                "has_gold_answers": True,
                "build_metadata": {
                    "source": "generated",
                    "status": "failed",
                    "params": {
                        "count": 5,
                        "neighbors_count": 1,
                        "concurrency_count": 1,
                        "llm_model_spec": "test:model",
                        "generation_mode": "vector",
                        "graph_expand_top_k": 1,
                    },
                },
                "created_by": "admin",
            },
        )
    yield kb_id, dataset_id

    async with job_connections.get_async_session_context() as session:
        job_ids = await session.scalars(
            select(BackgroundJobRecord.id).where(
                BackgroundJobRecord.type == "dataset_generation",
                BackgroundJobRecord.payload["kb_id"].as_string() == kb_id,
                BackgroundJobRecord.payload["dataset_id"].as_string() == dataset_id,
            )
        )
    for job_id in job_ids:
        await job_tracker.cancel_job(job_id)
        async with asyncio.timeout(60):
            while not await job_tracker.delete_job(job_id):
                if await job_tracker.get_job(job_id) is None:
                    break
                await asyncio.sleep(0.2)


async def test_resume_dataset_generation_enqueues_job(test_client, admin_headers, failed_dataset):
    kb_id, dataset_id = failed_dataset
    response = await test_client.post(
        f"/api/evaluation/knowledge-bases/{kb_id}/datasets/{dataset_id}/resume",
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload.get("message") == "success"
    assert payload.get("data", {}).get("job_id")
    assert payload.get("data", {}).get("message") == "评估数据集生成任务已恢复"


async def test_resume_dataset_generation_concurrent_calls_share_job(failed_dataset):
    """两个并发恢复调用只产生一个作业。"""
    kb_id, dataset_id = failed_dataset
    service = EvaluationService()
    results = await asyncio.gather(*(service.resume_dataset_generation(kb_id, dataset_id, "admin") for _ in range(2)))
    assert len({result["job_id"] for result in results}) == 1
