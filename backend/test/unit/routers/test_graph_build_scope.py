"""验证图谱构建请求的文件范围。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from yuxi.api.routers.knowledge import management


@pytest.fixture
def graph_client(monkeypatch):
    """建立真实路由和可观察的任务提交边界。"""
    app = FastAPI()
    app.include_router(management.knowledge)
    app.dependency_overrides[management.require_knowledge_base_manage] = lambda: SimpleNamespace(uid="user")
    start = AsyncMock(return_value=SimpleNamespace(id="job"))
    monkeypatch.setattr(management.graph_build, "start_graph_build", start)
    return TestClient(app), start


@pytest.mark.parametrize("request_args", [{"json": {"file_id": "a"}}, {"json": {"file_id": None}}, {"params": {"file_id": "a"}}])
def test_file_scope_cannot_submit_library_build(graph_client, request_args):
    """旧版单文件请求不能触发全库构建。"""
    client, start = graph_client
    response = client.post("/knowledge/knowledge-bases/kb/graph-build/index", **request_args)
    assert response.status_code == 400
    start.assert_not_awaited()


@pytest.mark.parametrize("body", [None, {}])
def test_graph_build_scope_is_preserved(graph_client, body):
    """空请求提交全库构建。"""
    client, start = graph_client
    url = "/knowledge/knowledge-bases/kb/graph-build/index"
    response = client.post(url) if body is None else client.post(url, json=body)
    assert response.status_code == 200
    start.assert_awaited_once_with("kb", operator_id="user")
