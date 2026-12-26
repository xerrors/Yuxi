from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.repositories.definitions import DEFAULT_SHARE_CONFIG
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services.definitions import serialize_agent_definition
from yuxi.modules.identity.models import User


@pytest.fixture(autouse=True)
def isolate_bound_definition_commit(monkeypatch):
    """权限单测隔离专属包发布，持久事务由真实 PG/HTTP 验证。"""

    async def commit(db, agent, user, **kwargs):
        await db.commit()

    monkeypatch.setattr("yuxi.modules.agents.services.definitions.commit_agent_definition", commit)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_id", ["ChatbotAgent", "Assistant"])
@pytest.mark.parametrize("include_configurable_items", [False, True])
async def test_serialize_agent_preserves_backend_response_contract(monkeypatch, backend_id, include_configurable_items):
    """统一响应保留权限，Assistant始终带身份且不提供通用配置描述。"""
    from yuxi.modules.agents.runtime.agent_backends import AGENT_BACKENDS
    from yuxi.modules.assistant.runtime.graph import Assistant

    monkeypatch.setitem(AGENT_BACKENDS, "Assistant", Assistant)
    agent = Agent(
        slug="test-agent",
        name="测试智能体",
        backend_id=backend_id,
        created_by="owner",
        visibility="private",
        config_json={"context": {}},
        share_config=DEFAULT_SHARE_CONFIG.copy(),
    )
    user = User(uid="owner", username="owner", role="user", password_hash="test")

    result = await serialize_agent_definition(None, agent, user=user, include_configurable_items=include_configurable_items)

    assert result["backend_id"] == backend_id
    assert "is_subagent" not in result
    assert result["name"] == "测试智能体"
    assert result["can_manage"] is True
    assert "metadata" in result
    assert "capabilities" not in result
    if backend_id == "Assistant":
        assert result["is_assistant"] is True
        assert "configurable_items" not in result
    else:
        assert "is_assistant" not in result
        assert ("configurable_items" in result) == include_configurable_items
        if include_configurable_items:
            assert "model" in result["configurable_items"]


@pytest.mark.asyncio
async def test_public_facts_uses_backend_approval_policy_for_legacy_snapshot(monkeypatch):
    """公开会话投影通过后端能力修复旧快照，不能在通用仓储猜测助理身份。"""
    from yuxi.modules.agents.runtime.agent_backends import AGENT_BACKENDS
    from yuxi.modules.assistant.runtime.graph import Assistant

    monkeypatch.setitem(AGENT_BACKENDS, "Assistant", Assistant)
    timestamp = datetime(2026, 12, 25, tzinfo=UTC)
    agent_session = SimpleNamespace(
        thread_id="assistant-thread",
        agent_id="assistant",
        config_snapshot={"tool_approval_mode": "default"},
        created_at=timestamp,
    )
    repository = SessionRepository(SimpleNamespace())
    repository.work_facts = AsyncMock(return_value=[(agent_session, None, None, 0, False)])
    repository.get_last_activity_for_threads = AsyncMock(return_value={})
    repository.db.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [("assistant", "Assistant")]))

    facts = await repository.public_facts([agent_session], uid="user", app_id=None)

    assert facts[0][-1] == "always_trust"
