"""精确任务读取保留人工问题，观察不恢复原任务。"""

import pytest
from sqlalchemy import event

from test.integration.services.agent_input_fixtures import SCOPE, sessions, start_input_run  # noqa: F401
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services.cooperation import SessionCooperationService, read_task_states
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.mark.parametrize(
    "details",
    [
        {"kind": "answer", "questions": [{"question_id": "q1", "question": "选择哪份资料？", "options": ["甲", "乙"]}]},
        {"kind": "approval", "calls": [{"call_id": "call1", "name": "write_file", "args": {"path": "/report.md"}}]},
        {"kind": "cooperation", "waits": [{"target_inputs": ["child-input"]}]},
    ],
)
async def test_exact_task_waitpoint_is_read_only_and_state_queries_omit_details(sessions, details):  # noqa: F811
    """从精确 Input 和 Turn 回读等待，后续轮次不能覆盖问题或触发恢复。"""
    source = await start_input_run(sessions)
    waitpoint = {"id": "original-wait", "run_id": "task-run", **details}
    async with sessions() as db:
        target = await SessionRepository(db).add_session(
            uid=SCOPE.uid, agent_id="main", thread_id="task-thread", project_id="input-project"
        )
        turn = AgentTurn(id="task-turn", thread_id=target.thread_id, uid=SCOPE.uid, status="waiting", waitpoint=waitpoint)
        db.add(turn)
        await db.flush()
        run = AgentRun(
            id="task-run",
            thread_id=target.thread_id,
            runtime_scope_id=target.thread_id,
            agent_slug="main",
            uid=SCOPE.uid,
            turn_id=turn.id,
            session_record_id=target.id,
            input_payload={},
            status="interrupted",
            run_type="chat",
        )
        db.add(run)
        await db.flush()
        turn.current_run_id = run.id
        db.add(
            AgentInput(
                id="task-input",
                thread_id=target.thread_id,
                uid=SCOPE.uid,
                agent_slug="main",
                kind="follow_up",
                status="consumed",
                messages=[],
                turn_id=turn.id,
                consumed_run_id=run.id,
                consumed_at=utc_now(),
            )
        )
        db.add(
            AgentTurn(
                id="later-turn",
                thread_id=target.thread_id,
                uid=SCOPE.uid,
                status="completed",
                waitpoint={"kind": "answer", "questions": [{"question": "不要读取相邻轮次"}]},
            )
        )
        await db.commit()

    async with sessions() as db:
        service = SessionCooperationService(db, run_id=source.id, uid=SCOPE.uid, worker_id="owner")
        by_input = await service.get_result(input_id="task-input")
        by_turn = await service.get_result(turn_id="task-turn")
        assert by_input == by_turn
        assert by_input["status"] == "waiting" and by_input["terminal"] is False
        assert by_input["waitpoint"] == waitpoint and by_input["output"] is None

        caller = await SessionRepository(db).get_session_by_thread_id("input-thread")
        queries = []

        def capture(_conn, _cursor, statement, _params, _context, _many):
            """检查真实查询选列，条件扫描不加载等待内容。"""
            queries.append(statement)

        connection = (await db.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", capture)
        try:
            [state] = await read_task_states(db, caller, input_ids=["task-input"])
        finally:
            event.remove(connection, "before_cursor_execute", capture)
        assert "waitpoint" not in state and "output" not in state
        assert queries and all("waitpoint" not in query and "messages.content" not in query for query in queries)

    async with sessions() as db:
        turn = await db.get(AgentTurn, "task-turn")
        assert (turn.status, turn.current_run_id, turn.waitpoint) == ("waiting", "task-run", waitpoint)
        assert (await db.get(AgentRun, "task-run")).status == "interrupted"
        assert (await db.get(AgentInput, "task-input")).turn_id == "task-turn"
        # 历史等待信息不因残留 JSON 被重新呈现为当前待办。
        turn.status = "completed"
        await db.commit()
    async with sessions() as db:
        service = SessionCooperationService(db, run_id=source.id, uid=SCOPE.uid, worker_id="owner")
        assert (await service.get_result(input_id="task-input"))["waitpoint"] is None
