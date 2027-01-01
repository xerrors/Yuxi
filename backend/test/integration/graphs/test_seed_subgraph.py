"""验证 Neo4j 发回的种子子图，避免 Python 二次截断掩盖传输越界。"""

from contextlib import nullcontext
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from yuxi.modules.knowledge.graphs.service import KnowledgeGraphService
from yuxi.modules.knowledge.repositories.graphs import KnowledgeGraphRepository

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.fixture(autouse=True)
def ready_snapshot(monkeypatch):
    """用例只核对 Neo4j 采样预算，文件与快照可见性由跨库集成测试覆盖。"""
    monkeypatch.setattr(KnowledgeGraphRepository, "read_snapshot", lambda *_: nullcontext((None, True)))


@pytest.mark.parametrize(("budget", "count", "expected_edges"), [(1, 1, 0), (2, 4, 4), (2, 5, 4)])
async def test_seed_subgraph_wire_budget(monkeypatch, budget, count, expected_edges):
    """恰好达到预算时保留全部边，超限时在 Neo4j 返回前截断。"""
    kb = f"pytest_seed_{uuid4().hex}"
    service = KnowledgeGraphService()
    monkeypatch.setattr(service.graph_repo, "visible_graph_ids", AsyncMock(return_value=({"chunk"}, {"seed"})))
    process = service._process_subgraph_record

    def check_record(record, limit, kb_id):
        """直接检查 Bolt record，再执行正常的图投影。"""
        assert len(record["nodes"]) == budget
        assert len(record["edges"]) == expected_edges
        return process(record, limit, kb_id)

    monkeypatch.setattr(service, "_process_subgraph_record", check_record)
    with service.driver.session() as session:
        try:
            session.run(
                f"CREATE (s:Entity:MilvusKB:`{kb}` {{entity_id:'seed', source_chunk_id:'chunk'}}), "
                f"(c:Chunk:MilvusKB:`{kb}` {{chunk_id:'chunk'}}) "
                "WITH s,c UNWIND range(1,$count) AS i CREATE (s)-[:MENTIONS {chunk_id:'chunk', idx:i}]->(c)",
                count=count,
            ).consume()
            result = await service.query_seed_subgraph(kb, entity_ids=["seed"], max_nodes=budget)
            assert len(result["nodes"]) == budget
            assert any(n["properties"].get("entity_id") == "seed" for n in result["nodes"])
            assert len(result["edges"]) == expected_edges
        finally:
            session.run(f"MATCH (n:`{kb}`) DETACH DELETE n").consume()


async def test_seed_subgraph_keeps_only_sampled_relationships(monkeypatch):
    """两跳端点的自环需要第三跳，不能进入采样子图。"""
    kb = f"pytest_seed_{uuid4().hex}"
    service = KnowledgeGraphService()
    monkeypatch.setattr(service.graph_repo, "visible_graph_ids", AsyncMock(return_value=({"chunk", "tip"}, {"seed"})))
    with service.driver.session() as session:
        try:
            session.run(
                f"CREATE (s:Entity:MilvusKB:`{kb}` {{entity_id:'seed', source_chunk_id:'chunk'}}), "
                f"(c:Chunk:MilvusKB:`{kb}` {{chunk_id:'chunk'}}), (t:Chunk:MilvusKB:`{kb}` {{chunk_id:'tip'}}), "
                "(s)-[:MENTIONS {chunk_id:'chunk'}]->(c)-[:RELATION {chunk_id:'tip'}]->(t), "
                "(t)-[:UNSAMPLED {chunk_id:'tip'}]->(t)"
            ).consume()
            result = await service.query_seed_subgraph(kb, entity_ids=["seed"], max_nodes=3)
            assert len(result["nodes"]) == 3
            assert sorted(edge["type"] for edge in result["edges"]) == ["MENTIONS", "RELATION"]
        finally:
            session.run(f"MATCH (n:`{kb}`) DETACH DELETE n").consume()


async def test_seed_subgraph_ranks_chunks_when_seeds_fill_node_budget(monkeypatch):
    """种子数达到节点预算时，独立采样路径仍保留可排名的正文。"""
    kb = f"pytest_seed_{uuid4().hex}"
    service = KnowledgeGraphService()
    seeds = {f"seed{i}": 1.0 for i in range(100)}
    chunks = {f"chunk{i}" for i in range(100)}
    monkeypatch.setattr(service.graph_repo, "visible_graph_ids", AsyncMock(return_value=(chunks, set(seeds))))
    with service.driver.session() as session:
        try:
            session.run(
                f"UNWIND range(0,99) AS i CREATE (s:Entity:MilvusKB:`{kb}` "
                "{entity_id:'seed'+toString(i), source_chunk_id:'chunk'+toString(i)}), "
                f"(c:Chunk:MilvusKB:`{kb}` {{chunk_id:'chunk'+toString(i)}}), "
                "(s)-[:MENTIONS {chunk_id:'chunk'+toString(i)}]->(c)"
            ).consume()
            ranked = await service.query_and_rank_chunks_by_ppr(kb, seeds, max_nodes=100, top_k=50, damping=0.85)
            assert len({chunk_id for chunk_id, score in ranked if chunk_id in chunks and score > 0}) == 50
        finally:
            session.run(f"MATCH (n:`{kb}`) DETACH DELETE n").consume()
