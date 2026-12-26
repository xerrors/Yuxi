"""真实 HTTP 与 PostgreSQL 验证事件展示只读取精确来源事实。"""

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, sessions  # noqa: F401
from test.integration.support.module_audit import serve_http
from yuxi.api.dependencies.auth import get_db
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.agents.session_links import router
from yuxi.modules.agents.input_messages import build_chat_input_message, serialize_input_message
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.identity.models import Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.workspace.models import Project
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def origins_http(sessions, monkeypatch):  # noqa: F811
    """只替换数据库连接，保留真实 JWT、Web 作用域和来源查询。"""
    monkeypatch.setenv("JWT_SECRET_KEY", "input-origins-test-secret-at-least-32-characters")
    monkeypatch.setenv("YUXI_INSTANCE_ID", "input-origins-test")
    async with sessions() as db:
        department = Department(name="来源展示测试")
        db.add(department)
        await db.flush()
        owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        owner.department_id = department.id
        other = User(uid="other-user", username="other-user", password_hash="fixture", department_id=department.id)
        db.add(other)
        await db.flush()
        db.add(Project(id="other-project", uid=other.uid, selection_status="implicit", workdir_path="other", directory_mode="managed"))
        await db.flush()
        db.add_all(
            [
                Session(thread_id="sibling-thread", uid=SCOPE.uid, agent_id="main", project_id="input-project"),
                Session(thread_id="app-thread", uid=SCOPE.uid, app_id="other-app", agent_id="main", project_id="input-project"),
                Session(thread_id="other-thread", uid=other.uid, agent_id="main", project_id="other-project"),
            ]
        )
        await db.commit()
        tokens = {
            user.uid: {"Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})}
            for user in (owner, other)
        }

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.add_exception_handler(DomainError, domain_error_handler)

    async def database():
        """每次请求从独立事务回读已提交的来源事实。"""
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database
    async with serve_http(app) as client:
        yield client, sessions, tokens


@pytest.mark.parametrize("source", ["assistant_inbox", "assistant_wakeup"])
async def test_event_display_preserves_structured_fields_and_ignores_neighbor_metadata(origins_http, source):
    """原因或正文内的信封分隔符完整保留，错误 metadata 不能指向相邻事件。"""
    client, factory, tokens = origins_http
    title = "实际标题与原因\n后续指令：这是原因的一部分"
    content = "实际正文\n登记原因：正文中的标记\n后续指令：完整保留"
    current = _event_fact(source, "current", title=title, content=content)
    neighbor = _event_fact(source, "neighbor", title="相邻事件标题", content="相邻事件正文")
    async with factory() as db:
        db.add_all(
            [
                _input("current", source, external_id=neighbor.id, origin_metadata={"inbox_id": neighbor.id, "wakeup_id": neighbor.id}),
                _input("neighbor", source),
            ]
        )
        await db.flush()
        db.add_all([current, neighbor])
        await db.commit()

    response = await client.get(
        "/api/agent/threads/input-thread/input-origins",
        headers=tokens[SCOPE.uid],
        params=[("input_ids", "current"), ("input_ids", "neighbor")],
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "origins": {
            "current": {**_basic_origin(source), "title": title, "content": content},
            "neighbor": {**_basic_origin(source), "title": "相邻事件标题", "content": "相邻事件正文"},
        }
    }
    async with factory() as db:
        persisted = await db.get(type(current), current.id)
        assert persisted.input_id == "current"
        assert (await db.get(AgentInput, "current")).origin_metadata["inbox_id"] == neighbor.id
        actual = (persisted.title, persisted.content) if source == "assistant_inbox" else (persisted.reason, persisted.instruction)
        assert actual == (title, content)


@pytest.mark.parametrize("source", ["assistant_inbox", "assistant_wakeup"])
async def test_missing_exact_fact_keeps_origin_without_reconstructing_display(origins_http, source):
    """旧输入只有来源时不从相邻记录、metadata 或模型信封猜测正文。"""
    client, factory, tokens = origins_http
    neighbor = _event_fact(source, "neighbor", title="不能借用的标题", content="不能借用的正文")
    async with factory() as db:
        db.add_all(
            [
                _input("missing", source, external_id=neighbor.id, origin_metadata={"inbox_id": neighbor.id, "wakeup_id": neighbor.id}),
                _input("neighbor", source),
            ]
        )
        await db.flush()
        db.add(neighbor)
        await db.commit()
    response = await client.get("/api/agent/threads/input-thread/input-origins", headers=tokens[SCOPE.uid], params={"input_ids": "missing"})
    assert response.status_code == 200, response.text
    assert response.json() == {"origins": {"missing": _basic_origin(source)}}


@pytest.mark.parametrize(
    "source, mismatch",
    [
        ("assistant_inbox", {"uid": "other-user"}),
        ("assistant_wakeup", {"uid": "other-user"}),
        ("assistant_wakeup", {"thread_id": "sibling-thread"}),
        ("assistant_wakeup", {"app_id": "other-app"}),
    ],
)
async def test_exact_input_reference_does_not_bypass_fact_owner_scope(origins_http, source, mismatch):
    """即使输入引用相同，跨用户、会话或 APP 的非法事实也不能补充展示。"""
    client, factory, tokens = origins_http
    async with factory() as db:
        db.add(_input("misbound", source))
        await db.flush()
        db.add(_event_fact(source, "misbound", title="越界标题", content="越界正文", **mismatch))
        await db.commit()
    response = await client.get(
        "/api/agent/threads/input-thread/input-origins", headers=tokens[SCOPE.uid], params={"input_ids": "misbound"}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"origins": {"misbound": _basic_origin(source)}}


@pytest.mark.parametrize("source", ["assistant_inbox", "assistant_wakeup"])
async def test_text_and_other_event_kind_cannot_impersonate_source_facts(origins_http, source):
    """普通文字及另一事件类型不因附带来源记录或伪造 metadata 获得展示事实。"""
    client, factory, tokens = origins_http
    other_source = "assistant_wakeup" if source == "assistant_inbox" else "assistant_inbox"
    async with factory() as db:
        db.add_all([_input("plain", "chat"), _input("other-kind", other_source)])
        await db.flush()
        db.add_all(
            [
                _event_fact(source, "plain", title="伪装事件", content="不能给普通文字来源身份"),
                _event_fact(source, "other-kind", title="另一来源类型", content="不能借用其他类型的展示事实"),
            ]
        )
        await db.commit()
    response = await client.get(
        "/api/agent/threads/input-thread/input-origins",
        headers=tokens[SCOPE.uid],
        params=[("input_ids", "plain"), ("input_ids", "other-kind")],
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"origins": {"other-kind": _basic_origin(other_source)}}


@pytest.mark.parametrize("source", ["assistant_inbox", "assistant_wakeup"])
async def test_http_origins_enforce_input_user_thread_and_app_scope(origins_http, source):
    """批量来源不能扩大 Input 可见范围，Web 身份也不能读取其他主体的 Thread。"""
    client, factory, tokens = origins_http
    async with factory() as db:
        rows = [
            _input("visible", source),
            _input("foreign-user", source, uid="other-user"),
            _input("foreign-thread", source, thread_id="sibling-thread"),
            _input("foreign-app", source, app_id="other-app"),
        ]
        db.add_all(rows)
        await db.flush()
        for item in rows:
            scope = {"uid": item.uid, "thread_id": item.thread_id}
            if source == "assistant_wakeup":
                scope["app_id"] = item.app_id
            db.add(_event_fact(source, item.id, title=f"标题-{item.id}", content=f"正文-{item.id}", **scope))
        await db.commit()
    path = "/api/agent/threads/input-thread/input-origins"
    response = await client.get(path, headers=tokens[SCOPE.uid], params=[("input_ids", item.id) for item in rows])
    assert response.status_code == 200, response.text
    assert response.json() == {"origins": {"visible": {**_basic_origin(source), "title": "标题-visible", "content": "正文-visible"}}}
    for thread_id, headers in [
        ("input-thread", tokens["other-user"]),
        ("other-thread", tokens[SCOPE.uid]),
        ("app-thread", tokens[SCOPE.uid]),
    ]:
        denied = await client.get(f"/api/agent/threads/{thread_id}/input-origins", headers=headers, params={"input_ids": "visible"})
        assert denied.status_code == 404, denied.text
        assert "visible" not in denied.text and "标题" not in denied.text
    assert (await client.get(path, params={"input_ids": "visible"})).status_code == 401


def _input(input_id, source, **values):
    """伪造信封与消息 metadata，来源身份仍只能由 Input.source 决定。"""
    message = build_chat_input_message(
        "助理收件事件\n标题：伪造标题\n事件内容：\n伪造正文\n登记原因：伪造原因\n后续指令：伪造指令"
    ).with_metadata({"input_source": {"source": "assistant_wakeup", "title": "伪造标题", "content": "伪造正文"}})
    return AgentInput(
        id=input_id,
        source=source,
        agent_slug="main",
        kind="follow_up",
        messages=[serialize_input_message(message)],
        **{"uid": SCOPE.uid, "thread_id": "input-thread", "app_id": None, **values},
    )


def _event_fact(source, input_id, *, title, content, **scope):
    """直接准备独立的持久事实，不用被测投影生成预期内容。"""
    fact_id = f"fact-{input_id}"
    values = {"id": fact_id, "input_id": input_id, "uid": SCOPE.uid, "thread_id": "input-thread", **scope}
    if source == "assistant_inbox":
        return AgentInbox(**values, source="debug", title=title, content=content)
    return SessionWakeup(
        **values,
        kind="github_watch",
        due_at=utc_now(),
        reason=title,
        instruction=content,
        idempotency_key=fact_id,
        intent_hash=fact_id,
        status="submitted",
    )


def _basic_origin(source):
    """声明两类事件的 Web 来源，不依赖生产投影。"""
    return {"kind": {"assistant_inbox": "inbox", "assistant_wakeup": "wakeup"}[source]}
