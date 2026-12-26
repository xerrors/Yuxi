"""Inbox 数据库与真实 HTTP 共用的助理输入装配。"""

from unittest.mock import AsyncMock

import pytest_asyncio
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, sessions  # noqa: F401
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.services import inbox
from yuxi.modules.identity.models import User


@pytest_asyncio.fixture
async def inbox_runtime(sessions, enabled_assistant, monkeypatch):  # noqa: F811, ARG001
    """使用真实接收和 PostgreSQL，只隔离提交后的调度。"""
    async with sessions() as db:
        user = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        user.role = "superadmin"
        agent = await db.scalar(select(Agent).where(Agent.slug == "main"))
        agent.backend_id = "Assistant"
        receiver = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        receiver.queue_paused = False
        db.add(Assistant(uid=SCOPE.uid, agent_id=agent.id, project_id="input-project", main_thread_id=receiver.thread_id))
        await db.commit()
    monkeypatch.setattr(inbox, "dispatch_next_input", AsyncMock(return_value=True))
    return sessions
