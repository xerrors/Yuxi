"""真实 HTTP 撤权后，知识工具不能继续读取。"""

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.extensions.mcp.repository import get_mcp_server
from yuxi.modules.extensions.mcp.service import resolve_runtime_mcp_tools
from yuxi.modules.knowledge.cache import delete_cached_kb_config
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.knowledge.repositories.bases import KnowledgeBaseRepository

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def test_knowledge_tools_reject_access_after_http_revocation(test_client, admin_headers, standard_user):
    """回读 PostgreSQL 撤权结果，Agent 和 Public 工具同时拒绝。"""
    load_models()
    owner = await test_client.get("/api/auth/me", headers=admin_headers)
    assert owner.status_code == 200, owner.text
    owner_uid = owner.json()["uid"]
    uid = standard_user["user"]["uid"]
    kb_id = f"pytest_access_{uuid.uuid4().hex[:12]}"
    share_config = {
        "version": 2,
        "read_scope": {"access_level": "user", "department_ids": [], "user_uids": [uid]},
        "manage_scope": None,
    }
    repository = KnowledgeBaseRepository()
    pg_manager.initialize()
    try:
        await repository.create(
            {
                "kb_id": kb_id,
                "name": kb_id,
                "kb_type": "milvus",
                "created_by": owner_uid,
                "share_config": share_config,
            }
        )
        async with pg_manager.get_async_session_context() as db:
            knowledge_server = await get_mcp_server(db, "knowledge")
        assert knowledge_server is not None and knowledge_server.auth_mode == "delegation"
        assembled = await resolve_runtime_mcp_tools(["knowledge"], uid=uid, context=SimpleNamespace(uid=uid, knowledges=[kb_id]))
        loaded = {tool.name: tool for tool in assembled["knowledge"]}
        listed = await loaded["list_kbs"].ainvoke({"type": "tool_call", "id": "list-access", "name": "list_kbs", "args": {}})
        assert listed.status == "success"
        assert [kb["kb_id"] for kb in listed.artifact["structured_content"]["knowledge_bases"]] == [kb_id]

        share_config["read_scope"]["user_uids"] = [owner_uid]
        changed = await test_client.put(
            f"/api/knowledge/knowledge-bases/{kb_id}",
            headers=admin_headers,
            json={"name": kb_id, "description": "", "share_config": share_config},
        )
        assert changed.status_code == 200, changed.text
        persisted = await repository.get_by_kb_id(kb_id)
        assert persisted is not None and persisted.share_config == share_config

        denied_result = await loaded["query_kb"].ainvoke(
            {"type": "tool_call", "id": "query-access", "name": "query_kb", "args": {"kb_id": kb_id, "query_text": "private"}}
        )
        assert denied_result.status == "error"
        assert "Knowledge tool failed (404)" in str(denied_result.content)
        denied = await test_client.post(
            "/api/v1/knowledge/tools/query_kb",
            headers=standard_user["headers"],
            json={"kb_id": kb_id, "query_text": "private"},
        )
        assert denied.status_code == 404, denied.text
    finally:
        async with pg_manager.get_async_session_context() as db:
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.kb_id == kb_id))
        await delete_cached_kb_config(kb_id)
        await pg_manager.close()
