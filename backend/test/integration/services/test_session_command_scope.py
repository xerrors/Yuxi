"""对话命令的访问边界在真实 PostgreSQL 上成立。"""

import pytest

from test.integration.services.agent_input_fixtures import sessions as sessions
from test.integration.services.agent_input_fixtures import start_input_run
from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.modules.agents.repositories.session_commands import SessionCommandRepository
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_user_app_and_thread_must_match_original_command(sessions):
    """知道命令 ID 的其他用户、APP 或对话都不能读取输出或登记停止。"""
    run = await start_input_run(sessions)
    now = utc_now()
    command_id = "a" * 32
    async with sessions.begin() as db:
        db.add(
            SessionCommand(
                id=command_id,
                uid=run.uid,
                app_id="app-a",
                thread_id=run.thread_id,
                run_id=run.id,
                owner="owner",
                command="sleep 60",
                started_at=now,
                timeout_seconds=60,
                observed_at=now,
                detached=True,
                status="running",
                output="original",
                truncated=False,
            )
        )
    async with sessions.begin() as db:
        repo = SessionCommandRepository(db)
        for scope in (
            (run.uid, None, run.thread_id),
            (run.uid, "app-b", run.thread_id),
            ("other", "app-a", run.thread_id),
            (run.uid, "app-a", "other-thread"),
        ):
            assert await repo.list(*scope) == []
            for stop in (False, True):
                with pytest.raises(ResourceNotFoundError):
                    await repo.get(*scope, command_id, stop=stop)
    async with sessions() as oracle:
        row = await oracle.get(SessionCommand, command_id)
        assert not row.stop_requested and row.output == "original"
        visible = await SessionCommandRepository(oracle).list(run.uid, "app-a", run.thread_id)
        assert [item["command_id"] for item in visible] == [command_id]


@pytest.mark.parametrize("first", ["window", "executor", "run_ended"])
async def test_executor_and_soft_window_claim_the_same_row(sessions, monkeypatch, first):
    """先到的是执行接手或软窗口撤回，迟到和重放都不能执行命令。"""
    import asyncio

    from sqlalchemy import select, text

    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.repositories.sandbox import SandboxRepository

    run = await start_input_run(sessions)
    command_id = "b" * 32
    scope = run.uid, None, run.thread_id
    async with sessions.begin() as db:
        repo = SessionCommandRepository(db)
        assert await repo.register(*scope, command_id, run.id, "owner", "exit 7", 60) == command_id
        assert await repo.register(*scope, command_id, run.id, "owner", "exit 0", 60) is None
        schema = await db.scalar(text("select current_schema()"))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    executor = SandboxRepository()

    def claim(owner="owner", command="exit 7", timeout=60):
        """从同步 executor 打开独立数据库连接。"""
        with executor.connect() as connection:
            connection.execute("SELECT set_config('application_name', %s, false)", (schema,))
            return executor.claim_model_launch(connection, run.uid, run.id, owner, command_id, command, timeout)

    for args in (("other", "exit 7", 60), ("owner", "exit 0", 60), ("owner", "exit 7", 99)):
        assert not claim(*args)
    admitted = first == "executor"
    if admitted:
        assert claim()
        assert not claim()
    if first == "window":
        async with sessions.begin() as db:
            await db.scalar(select(AgentRun.id).where(AgentRun.id == run.id).with_for_update(key_share=True))
            late = asyncio.create_task(asyncio.to_thread(claim))
            async with asyncio.timeout(5):
                while True:
                    async with sessions() as oracle:
                        blocked = await oracle.scalar(
                            text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name=:name AND wait_event_type='Lock')"),
                            {"name": schema},
                        )
                    if blocked:
                        break
                    await asyncio.sleep(0.05)
            assert not await SessionCommandRepository(db).detach_or_revoke(command_id, "owner")
        assert not await late
    elif admitted:
        async with sessions.begin() as db:
            assert await SessionCommandRepository(db).detach_or_revoke(command_id, "owner")
        assert not claim()
    async with sessions.begin() as db:
        old = await db.get(AgentRun, run.id)
        old.status = "completed"
        old.worker_id = old.lease_expires_at = None
    assert not claim()
    async with sessions() as oracle:
        row = await oracle.get(SessionCommand, command_id)
        assert row.detached is admitted
        assert row.status == {"executor": "running", "window": "not_started", "run_ended": "starting"}[first]
        assert await SessionCommandRepository(oracle).has_launch_for_run(run.id) is admitted


async def test_same_checkpoint_call_stays_claimed_after_resume(sessions):
    """原工具调用只执行一次，接续轮使用不同模型消息时可以重新调用工具。"""
    from types import SimpleNamespace

    from yuxi.modules.agents.repositories.runs import AgentRunRepository
    from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
    from yuxi.modules.agents.runtime.sandbox.run_commands import RunCommands
    from yuxi.modules.agents.services.run_lifecycle import complete_run_runtime_cleanup

    run = await start_input_run(sessions)
    scope = {"thread_id": run.thread_id, "turn_id": run.turn_id, "uid": run.uid, "app_id": run.app_id}
    launches = []

    def execute(command, timeout, observation):
        """记录收到运行授权的唯一入口。"""
        launches.append(observation.id)
        return CommandResult("exited", command, 0)

    backend = SimpleNamespace(command_timeout_seconds=60, execute_model_command=execute)
    initial = RunCommands(run_id=run.id, worker_id="owner", **scope)
    original, result = await initial.execute("original-message", "same-call", "printf once", None, backend)
    assert result == CommandResult("exited", "printf once", 0)
    async with sessions.begin() as db:
        runs = AgentRunRepository(db)
        interrupted, finished = await runs.set_terminal_status(run.id, status="interrupted", worker_id="owner")
        assert finished
        resumed = await runs.create_run(
            run_id="resume-shell",
            thread_id=run.thread_id,
            uid=run.uid,
            agent_slug=run.agent_slug,
            turn_id=run.turn_id,
            session_record_id=run.session_record_id,
            resume_from_run_id=run.id,
            run_type="resume",
            input_payload={},
        )
    assert await complete_run_runtime_cleanup(interrupted)
    async with sessions.begin() as db:
        _, acquired = await AgentRunRepository(db).mark_running(resumed.id, worker_id="new-owner", lease_seconds=60)
        assert acquired
    continuation = RunCommands(run_id=resumed.id, worker_id="new-owner", **scope)
    same, replay = await continuation.execute("original-message", "same-call", "printf once", None, backend)
    assert same == original and replay.status == "unknown"
    newer, result = await continuation.execute("next-message", "same-call", "printf other", None, backend)
    assert result.exit_code == 0 and newer != original
    assert launches == [original, newer]
    async with sessions() as db:
        for identity in launches:
            row = await db.get(SessionCommand, identity)
            assert row.status == "exited" and not row.detached and row.command == ""
