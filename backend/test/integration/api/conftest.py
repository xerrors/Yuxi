"""API 集成测试的跨用例 fixture。"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import pytest_asyncio
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, sessions  # noqa: F401
from test.integration.support.assistant_inbox import inbox_runtime  # noqa: F401


@dataclass(frozen=True)
class ApiKeyIssue:
    """保存签发响应及后续认证信息。"""

    response: httpx.Response
    key_id: int
    headers: dict[str, str]


@pytest_asyncio.fixture
async def api_key_factory(test_client, admin_headers):
    """签发临时 API Key，并在用例结束时回收仍有效的 Key。"""
    issued: list[tuple[int, dict[str, str]]] = []

    async def issue(payload: dict, *, owner_headers=None, cleanup_headers=None) -> ApiKeyIssue:
        """创建一个临时 Key，并记录其回收身份。"""
        request_headers = owner_headers or admin_headers
        response = await test_client.post("/api/user/apikey/", json=payload, headers=request_headers)
        assert response.status_code == 200, response.text
        data = response.json()
        key_id = data["api_key"]["id"]
        secret = data["secret"]
        deletion_headers = cleanup_headers or request_headers
        if not any(issued_id == key_id for issued_id, _ in issued):
            issued.append((key_id, deletion_headers))
        return ApiKeyIssue(
            response=response,
            key_id=key_id,
            headers={"Authorization": f"Bearer {secret}"},
        )

    yield issue

    for key_id, headers in reversed(issued):
        response = await test_client.delete(f"/api/user/apikey/{key_id}", headers=headers)
        assert response.status_code in {200, 404}, response.text


@pytest_asyncio.fixture
async def assistant_http(inbox_runtime, monkeypatch):  # noqa: F811
    """只覆盖数据库连接来源，真实JWT、权限依赖、路由和service保持装配。"""
    from fastapi import FastAPI

    from test.integration.support.module_audit import serve_http
    from yuxi.api.errors import domain_error_handler
    from yuxi.api.routers.agents.assistant import router
    from yuxi.api.routers.public_v1.agents import public_agents_router
    from yuxi.api.routers.schedules import scheduled_agents
    from yuxi.modules.assistant.services.profile import create_assistant
    from yuxi.modules.identity.models import Department, User
    from yuxi.modules.identity.security import AuthUtils
    from yuxi.shared.errors import DomainError

    factory = inbox_runtime
    monkeypatch.setenv("JWT_SECRET_KEY", "inbox-http-test-secret-at-least-32-characters")
    monkeypatch.setenv("YUXI_INSTANCE_ID", "inbox-http-test")
    async with factory() as db:
        department = Department(name="inbox-test")
        db.add(department)
        await db.flush()
        owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        owner.department_id = department.id
        other = User(uid="other-user", username="other-user", password_hash="fixture", department_id=department.id, role="user")
        db.add(other)
        await db.commit()
        await create_assistant(db, user=other, name="另一位助理", avatar="/icons/assistant/leaf.svg")
        tokens = {
            user.uid: {"Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})}
            for user in (owner, other)
        }
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.include_router(public_agents_router, prefix="/api")
    app.include_router(scheduled_agents, prefix="/api")
    app.add_exception_handler(DomainError, domain_error_handler)

    async with serve_http(app) as client:
        yield client, factory, tokens
