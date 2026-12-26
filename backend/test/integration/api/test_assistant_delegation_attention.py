"""真实 HTTP 和 PostgreSQL 验证助理直属委派树的观察范围。"""

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.definitions import DEFAULT_SHARE_CONFIG
from yuxi.modules.agents.services.cooperation import tree_snapshot
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.identity.models import User
from yuxi.modules.workspace.models import Project

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def delegation_http(assistant_http):
    """委派观察使用普通用户身份，并创建其可选执行 Agent。"""
    client, factory, tokens = assistant_http
    async with factory() as db:
        owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        owner.role = "user"
        db.add(
            Agent(
                slug="executor-agent",
                backend_id="ChatbotAgent",
                name="执行者",
                created_by=owner.uid,
                share_config=DEFAULT_SHARE_CONFIG.copy(),
            )
        )
        await db.commit()
    source = await start_input_run(factory)
    return client, factory, tokens, source.id


@pytest.mark.parametrize(
    "root_status, root_turn_status", [("active", "waiting"), ("archived", "waiting"), ("deleted", "waiting"), ("active", "completed")]
)
async def test_assistant_summary_observes_direct_root_tree_with_user_app_and_deletion_scope(delegation_http, root_status, root_turn_status):
    """只返回直属委派根的同树成员，独立根及非法来源范围不扩大观察。"""
    client, factory, tokens, source_run_id = delegation_http
    async with factory() as db:
        db.add(
            Project(id="delegated-project", uid=SCOPE.uid, selection_status="implicit", workdir_path="delegated", directory_mode="managed")
        )
        await db.flush()
        root = Session(
            thread_id="executor",
            uid=SCOPE.uid,
            agent_id="executor-agent",
            project_id="delegated-project",
            created_by_run_id=source_run_id,
            status=root_status,
        )
        db.add(root)
        await db.flush()
        root_turn, root_run = await _execution(db, root, status=root_turn_status, waiting_for="cooperation")
        child = Session(
            thread_id="child",
            uid=SCOPE.uid,
            agent_id="executor-agent",
            project_id=root.project_id,
            parent_thread_id=root.thread_id,
            tree_root_thread_id=root.thread_id,
            created_by_run_id=root_run.id,
        )
        db.add(child)
        await db.flush()
        child_turn, child_run = await _execution(db, child, status="waiting", waiting_for="answer")
        grandchild = Session(
            thread_id="grandchild",
            uid=SCOPE.uid,
            agent_id="executor-agent",
            project_id=root.project_id,
            parent_thread_id=child.thread_id,
            tree_root_thread_id=root.thread_id,
            created_by_run_id=child_run.id,
        )
        db.add(grandchild)
        await db.flush()
        grandchild_turn, _ = await _execution(db, grandchild, status="waiting", waiting_for="approval")
        other_binding = await db.get(Assistant, "other-user")
        other_agent = await db.get(Agent, other_binding.agent_id)
        db.add_all(
            [
                Session(thread_id="unrelated", uid=SCOPE.uid, agent_id="executor-agent", project_id="input-project"),
                Session(
                    thread_id="executor-new-root",
                    uid=SCOPE.uid,
                    agent_id="executor-agent",
                    project_id="input-project",
                    created_by_run_id=root_run.id,
                ),
                Session(
                    thread_id="other-app-root",
                    uid=SCOPE.uid,
                    app_id="other-app",
                    agent_id="executor-agent",
                    project_id="input-project",
                    created_by_run_id=source_run_id,
                ),
                Session(
                    thread_id="other-user-root",
                    uid="other-user",
                    agent_id=other_agent.slug,
                    project_id=other_binding.project_id,
                    created_by_run_id=source_run_id,
                ),
                Session(
                    thread_id="direct-child",
                    uid=SCOPE.uid,
                    agent_id="executor-agent",
                    project_id="input-project",
                    parent_thread_id="input-thread",
                    tree_root_thread_id="input-thread",
                    created_by_run_id=source_run_id,
                ),
                Session(
                    thread_id="deleted-child",
                    uid=SCOPE.uid,
                    agent_id="executor-agent",
                    project_id=root.project_id,
                    status="deleted",
                    parent_thread_id=root.thread_id,
                    tree_root_thread_id=root.thread_id,
                    created_by_run_id=root_run.id,
                ),
                Session(
                    thread_id="other-app-child",
                    uid=SCOPE.uid,
                    app_id="other-app",
                    agent_id="executor-agent",
                    project_id=root.project_id,
                    parent_thread_id=root.thread_id,
                    tree_root_thread_id=root.thread_id,
                    created_by_run_id=root_run.id,
                ),
            ]
        )
        hidden_root = Session(
            thread_id="hidden-assistant-root",
            uid=SCOPE.uid,
            agent_id="main",
            project_id="input-project",
            created_by_run_id=source_run_id,
        )
        db.add(hidden_root)
        await db.flush()
        db.add(
            Session(
                thread_id="hidden-root-child",
                uid=SCOPE.uid,
                agent_id="executor-agent",
                project_id="input-project",
                parent_thread_id=hidden_root.thread_id,
                tree_root_thread_id=hidden_root.thread_id,
            )
        )
        await db.commit()
        expected_turns = {root.thread_id: root_turn.id, child.thread_id: child_turn.id, grandchild.thread_id: grandchild_turn.id}
    response = await client.get("/api/assistant/sessions", headers=tokens[SCOPE.uid])
    assert response.status_code == 200, response.text
    rows = response.json()["sessions"]
    expected_ids = set() if root_status == "deleted" else {"executor", "child", "grandchild"}
    assert {row["session_id"] for row in rows} == expected_ids
    active_response = await client.get("/api/assistant/sessions?active_only=true", headers=tokens[SCOPE.uid])
    assert active_response.status_code == 200
    active_ids = {row["session_id"] for row in active_response.json()["sessions"]}
    assert active_ids == (expected_ids - {"executor"} if root_turn_status == "completed" else expected_ids)
    if expected_ids:
        assert [row["session_id"] for row in rows] == ["executor", "child", "grandchild"]
        assert {row["session_id"]: row["turn_id"] for row in rows} == expected_turns
        assert {row["session_id"]: (row["turn_status"], row["waiting_for"]) for row in rows} == {
            "executor": (root_turn_status, "cooperation"),
            "child": ("waiting", "answer"),
            "grandchild": ("waiting", "approval"),
        }
        assert next(row for row in rows if row["session_id"] == "executor")["result_run_id"] == (
            root_run.id if root_turn_status == "completed" else None
        )
        assert all("output" not in row and "config_snapshot" not in row for row in rows)
    other = await client.get("/api/assistant/sessions", headers=tokens["other-user"])
    assert other.status_code == 200 and other.json()["sessions"] == []
    assert (await client.get("/api/assistant/sessions")).status_code == 401

    from types import SimpleNamespace

    from yuxi.modules.assistant.runtime.tasks import create_assistant_task_tools

    context = SimpleNamespace(run_id=source_run_id, uid=SCOPE.uid, worker_id="owner", _cooperation_config_snapshot=None)
    directory = next(tool for tool in create_assistant_task_tools() if tool.name == "list_sessions")
    listing = await directory.coroutine(runtime=SimpleNamespace(context=context, tool_call_id="list-delegated"))
    assert listing == {"scope": "delegated", **response.json()}

    async with factory() as db:
        main = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        ordinary = await tree_snapshot(db, main)
        assert {row["session_id"] for row in ordinary["sessions"]} == {"input-thread", "direct-child"}
        all_rows = await CooperationRepository(db).directory(main, all_projects=True)
        all_ids = {member.thread_id for member, _ in all_rows}
        # 通用目录允许同 Agent 的其他根；助理的委派摘要只列普通执行 Agent。
        assert {"unrelated", "executor-new-root", "hidden-assistant-root"} <= all_ids
        assert (
            not {
                "input-thread",
                "direct-child",
                other_binding.main_thread_id,
                "other-app-root",
                "other-user-root",
                "other-app-child",
                "deleted-child",
            }
            & all_ids
        )
        assert {"executor", "child", "grandchild"} & all_ids == ({"child", "grandchild"} if root_status == "deleted" else expected_ids)


async def test_delegated_trees_keep_root_creation_order_after_updates(delegation_http):
    """跨树按根创建顺序返回；可见后代的插入时间和会话更新均不改变树的位置。"""
    from datetime import UTC, datetime, timedelta

    client, factory, tokens, source_run_id = delegation_http
    first = datetime(2026, 11, 1, tzinfo=UTC)
    later = first + timedelta(minutes=1)
    async with factory() as db:
        for name, created in [("middle", later), ("newest", later), ("oldest", first)]:
            root = Session(
                thread_id=name,
                uid=SCOPE.uid,
                agent_id="executor-agent",
                project_id="input-project",
                created_by_run_id=source_run_id,
                created_at=created,
            )
            db.add(root)
            await db.flush()
            child = Session(
                thread_id=f"{name}-child",
                uid=SCOPE.uid,
                agent_id=root.agent_id,
                project_id=root.project_id,
                parent_thread_id=name,
                tree_root_thread_id=name,
            )
            db.add(child)
            await db.flush()
            await _execution(db, child, status="waiting", waiting_for="answer")
        await db.commit()

    async def check_order():
        """从独立 HTTP 请求核对完整资料与仅含活跃后代的目录。"""
        for active_only, expected in [
            (False, ["oldest", "oldest-child", "middle", "middle-child", "newest", "newest-child"]),
            (True, ["oldest-child", "middle-child", "newest-child"]),
        ]:
            response = await client.get("/api/assistant/sessions", params={"active_only": active_only}, headers=tokens[SCOPE.uid])
            assert response.status_code == 200, response.text
            assert [row["session_id"] for row in response.json()["sessions"]] == expected

    await check_order()
    async with factory() as db:
        for member in await db.scalars(select(Session).where(Session.thread_id.in_(["oldest", "middle-child"]))):
            member.title = "更新了标题"
        await db.commit()
    await check_order()


async def test_delegated_summary_preserves_status_above_asyncpg_bind_limit(delegation_http):
    """完整委派历史超过单次参数上限时，仍能精确读取真实等待与排队状态。"""
    from yuxi.modules.agents.models.inputs import AgentInput

    _, factory, _, source_run_id = delegation_http
    async with factory() as db:
        await db.execute(
            text(
                "INSERT INTO sessions (thread_id, tree_root_thread_id, uid, agent_id, project_id, created_by_run_id, status, is_pinned) "
                "SELECT 'task-' || n, 'task-' || n, :uid, 'executor-agent', 'input-project', :source, 'active', false "
                "FROM generate_series(1, 32768) AS n"
            ),
            {"uid": SCOPE.uid, "source": source_run_id},
        )
        target = await db.scalar(select(Session).where(Session.thread_id == "task-32768"))
        turn, run = await _execution(db, target, status="waiting", waiting_for="cooperation")
        db.add(
            AgentInput(
                id="pending",
                thread_id=target.thread_id,
                uid=SCOPE.uid,
                agent_slug=target.agent_id,
                kind="follow_up",
                messages=[{"role": "user", "content": [{"type": "text", "text": "后续工作"}]}],
            )
        )
        await db.flush()

        main = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        rows = await CooperationRepository(db).summary(main, delegated=True)
        assert {member.thread_id for member, *_ in rows} == {f"task-{n}" for n in range(1, 32769)}
        assert [(member.thread_id, latest.id, status, pending) for member, latest, status, pending in rows if latest or pending] == [
            (target.thread_id, turn.id, run.status, True)
        ]


async def _execution(db, member, *, status: str, waiting_for: str):
    """为查询 oracle 建立同一成员的明确 Turn/Run 归属。"""
    turn = AgentTurn(
        id=f"turn-{member.thread_id}", thread_id=member.thread_id, uid=member.uid, status=status, waitpoint={"kind": waiting_for}
    )
    db.add(turn)
    await db.flush()
    run = AgentRun(
        id=f"run-{member.thread_id}",
        thread_id=member.thread_id,
        runtime_scope_id=member.tree_root_thread_id,
        agent_slug=member.agent_id,
        uid=member.uid,
        turn_id=turn.id,
        session_record_id=member.id,
        status="completed" if status == "completed" else "interrupted",
        run_type="chat",
        input_payload={"context_snapshot": {}},
    )
    db.add(run)
    await db.flush()
    turn.current_run_id = run.id
    if status == "completed":
        turn.result_run_id = run.id
    return turn, run
