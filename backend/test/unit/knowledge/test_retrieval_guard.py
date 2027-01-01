"""检索入口覆盖参数的拒绝与收窄。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from yuxi.modules.knowledge.graphs import milvus_graph_vector_store as graph_module
from yuxi.modules.knowledge.implementations import milvus as milvus_module
from yuxi.modules.knowledge.implementations.milvus import MilvusKB
from yuxi.modules.knowledge.read_models import KnowledgeBaseConfig
from yuxi.modules.knowledge.repositories.files import MAX_FILTER_FILE_IDS
from yuxi.modules.knowledge.services.retrieval import normalize_query_overrides
from yuxi.modules.knowledge.storage import milvus as storage
from yuxi.shared.errors import InvalidInputError

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def offline_retrieval(monkeypatch):
    """隔离重排序目录和构造检索器时的数据库连接。"""

    monkeypatch.setattr(milvus_module.model_cache, "get_all_specs", lambda _kind=None: [])
    for module in (milvus_module, graph_module):
        monkeypatch.setattr(module, "connections", Mock())
        monkeypatch.setattr(module, "db", Mock(list_database=Mock(return_value=["yuxi"])))


def test_query_override_rejects_unknown_keys_and_oversized_top_k():
    """调用方不能注入表达式，也不能用超出声明的 top_k 扩大召回。"""

    with pytest.raises(InvalidInputError, match="不支持的检索参数"):
        normalize_query_overrides(MilvusKB, {"expr": 'file_id == "other"'})
    with pytest.raises(InvalidInputError, match="超出允许范围"):
        normalize_query_overrides(MilvusKB, {"final_top_k": MAX_FILTER_FILE_IDS})


@pytest.mark.parametrize(
    "mode,has_graph,status",
    [("hybrid", True, "ready"), ("keyword", True, "ready"), ("keyword", False, "ready"), ("keyword", True, "stale")],
)
async def test_graph_search_encodes_question_once_per_request(monkeypatch, tmp_path, mode, has_graph, status):
    """正文、实体、关系共用本次查询的向量。没有图集合时，关键词检索无需请求模型。"""
    vectors = [[0.6, 0.8]]
    model = SimpleNamespace(batch_encode=Mock(return_value=vectors), abatch_encode=AsyncMock(return_value=vectors))
    monkeypatch.setattr(storage, "select_embedding_model", lambda spec: model)
    monkeypatch.setattr(milvus_module.KnowledgeFileRepository, "list_active_generations", AsyncMock(return_value=[]))
    monkeypatch.setattr(milvus_module.utility, "has_collection", lambda name, **kwargs: name == "docs" or has_graph)
    searches = {}

    graph_hits = {
        graph_module.graph_entity_collection_name("docs"): {"id": "entity"},
        graph_module.graph_triple_collection_name("docs"): {"source_id": "source", "target_id": "target"},
    }

    class Collection:
        def __init__(self, name, using):
            self.name = name

        def load(self):
            pass

        def search(self, **kwargs):
            searches[self.name] = kwargs.get("data")
            if self.name == "docs":
                return []
            # 模拟 Milvus 只返回查询要求的字段，漏掉关系端点会影响种子权重。
            hit = graph_hits[self.name]
            entity = {key: hit.get(key) for key in kwargs["output_fields"]}
            return [[SimpleNamespace(entity=entity, distance=1.0)]]

        hybrid_search = search

    for module in (milvus_module, graph_module):
        monkeypatch.setattr(module, "Collection", Collection)

    kb = MilvusKB(str(tmp_path), milvus_db="yuxi")
    monkeypatch.setattr(milvus_module, "has_published_graph", AsyncMock(return_value=status == "ready"))
    rank = AsyncMock(return_value=[])
    monkeypatch.setattr(kb.graph_service, "query_and_rank_chunks_by_ppr", rank)
    config = KnowledgeBaseConfig(kb_id="docs", kb_type="milvus", embedding_model_spec="local:embedding")
    await kb.aquery("查询词", "docs", config=config, search_mode=mode, use_graph_retrieval=True)

    assert "docs" in searches
    has_graph = has_graph and status == "ready"
    assert [value for name, value in searches.items() if name != "docs"] == ([vectors, vectors] if has_graph else [])
    assert model.batch_encode.call_count + model.abatch_encode.await_count == (1 if has_graph else 0)
    if has_graph:
        assert rank.await_args.args[0] == "docs"
        assert rank.await_args.args[1] == pytest.approx({"entity": 5 / 13, "source": 4 / 13, "target": 4 / 13})
    else:
        rank.assert_not_awaited()


async def test_hybrid_search_preserves_lane_limits_scores_and_highlights(monkeypatch, tmp_path):
    """混合召回沿用两种单独查询的条件。补查高亮可能乱序，不得改变排名和分数。"""
    collection = Mock()
    kb = MilvusKB(str(tmp_path), milvus_db="yuxi")
    monkeypatch.setattr(kb, "_get_existing_milvus_collection", AsyncMock(return_value=collection))
    monkeypatch.setattr(kb, "_hydrate_chunk_sources", AsyncMock(side_effect=lambda _, chunks: chunks))
    monkeypatch.setattr(milvus_module.KnowledgeFileRepository, "list_active_generations", AsyncMock(return_value=[("manual", 2)]))
    monkeypatch.setattr(milvus_module, "get_embedding_function", lambda *args, **kwargs: lambda _: [[0.6, 0.8]])
    config = KnowledgeBaseConfig(kb_id="docs", kb_type="milvus", embedding_model_spec="local:embedding")
    options = dict(config=config, final_top_k=4, bm25_top_k=7, bm25_drop_ratio_search=0.12, similarity_threshold=0.8)

    def hit(chunk_id, score, text=""):
        highlight = {"content": {"fragments": [f"\ue000{text}\ue001"]}} if text else None
        return SimpleNamespace(entity={"chunk_id": chunk_id, "file_id": "manual"}, distance=score, highlight=highlight)

    hits = [[hit("a", 0.9), hit("b", 0.4)]]
    collection.search.side_effect = [hits, hits, [[hit("b", 0.99, "乙"), hit("a", 0.1, "甲")]]]
    collection.hybrid_search.return_value = hits
    vector = await kb.aquery("查询词", "docs", search_mode="vector", **options)
    keyword = await kb.aquery("查询词", "docs", search_mode="keyword", **options)
    hybrid = await kb.aquery("查询词", "docs", search_mode="hybrid", **options)

    assert [chunk["score"] for chunk in vector] == [0.9]
    assert [chunk["bm25_score"] for chunk in keyword] == [0.9, 0.4]
    assert [(chunk["metadata"]["chunk_id"], chunk["hybrid_score"], chunk["highlights"][0][0]["text"]) for chunk in hybrid] == [
        ("a", 0.9, "甲"),
        ("b", 0.4, "乙"),
    ]
    dense, sparse, highlight = (call.kwargs for call in collection.search.call_args_list)
    assert (dense["limit"], sparse["limit"], highlight["limit"]) == (4, 7, 2)
    assert sparse["param"]["params"]["drop_ratio_search"] == 0.12
    assert dense["expr_params"] == sparse["expr_params"] == {"files_2": ["manual"]}
    assert highlight["expr"] == 'chunk_id in ["a", "b"]' and "expr_params" not in highlight
    for request, single in zip(collection.hybrid_search.call_args.kwargs["reqs"], (dense, sparse), strict=True):
        for key in ("data", "anns_field", "limit", "param", "expr", "expr_params"):
            assert getattr(request, key) == single[key]


def test_query_override_keeps_declared_values_and_caps_file_ids():
    guarded = normalize_query_overrides(
        MilvusKB,
        {"final_top_k": 10, "file_name": " 报告 ", "file_ids": ["file-1", "file-1"]},
    )

    assert guarded == {"final_top_k": 10, "file_name": "报告", "file_ids": ["file-1"]}
    with pytest.raises(InvalidInputError, match="file_ids"):
        normalize_query_overrides(MilvusKB, {"file_ids": ["file-1"] * (MAX_FILTER_FILE_IDS + 1)})


@pytest.mark.asyncio
async def test_query_route_rejects_override_and_foreign_file_ids(monkeypatch):
    from yuxi.api.routers.knowledge import management
    from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
    from yuxi.modules.knowledge.runtime import knowledge_base

    calls = []

    async def get_kb_config(_kb_id):
        return SimpleNamespace(kb_type="milvus", query_options={})

    async def retrieve(kb_id, _query, **kwargs):
        """提供生产入口的标准片段，旁路调用不能满足断言。"""
        calls.append((kb_id, kwargs))
        metadata = {"score": 0, "score_type": "cosine", "highlights": [[{"text": "正文", "matched": True}]]}
        chunk = {"id": "chunk-1", "kb_id": kb_id, "file_id": "file-1", "content": "正文", "metadata": metadata}
        return {"kb_id": kb_id, "results": [chunk]}

    async def list_live_file_ids(self, *, kb_id, file_ids):
        del self, kb_id
        return [file_id for file_id in file_ids if file_id == "file-1"]

    monkeypatch.setattr(knowledge_base, "get_kb_config", get_kb_config)
    monkeypatch.setattr(knowledge_base, "retrieve", retrieve)
    monkeypatch.setattr(KnowledgeFileRepository, "list_live_file_ids", list_live_file_ids)
    user = SimpleNamespace(uid="reader")

    with pytest.raises(InvalidInputError, match="超出允许范围"):
        await management.query_test("kb-1", query="问题", meta={"final_top_k": 1000}, current_user=user)
    with pytest.raises(InvalidInputError, match="不属于该知识库"):
        await management.query_knowledge_base(
            "kb-1",
            query="问题",
            meta={"file_ids": ["file-other"]},
            current_user=user,
        )

    assert calls == []
    result = await management.query_test("kb-1", query="问题", meta={"file_ids": ["file-1"], "final_top_k": 4}, current_user=user)
    highlights = [[{"text": "正文", "matched": True}]]
    assert result == [
        {
            "id": "chunk-1",
            "kb_id": "kb-1",
            "file_id": "file-1",
            "content": "正文",
            "metadata": {"score": 0, "score_type": "cosine", "highlights": highlights},
            "score": 0,
            "score_type": "cosine",
            "highlights": highlights,
        }
    ]
    assert calls == [("kb-1", {"file_ids": ["file-1"], "final_top_k": 4})]
