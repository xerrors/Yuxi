"""对话命令的访问边界在真实 PostgreSQL 上成立。"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from test.integration.services.agent_input_fixtures import sessions as sessions
from test.integration.services.agent_input_fixtures import start_input_run
from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.modules.agents.repositories.session_commands import SessionCommandRepository
from yuxi.modules.agents.runtime.sandbox import run_commands
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_user_app_and_thread_must_match_original_command(sessions):
    """知道命令 ID 的其他用户、APP 或对话都不能读取输出。"""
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
                output="original" + "结" * 1024,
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
            with pytest.raises(ResourceNotFoundError):
                await repo.get_result(*scope, command_id)
    async with sessions() as oracle:
        row = await oracle.get(SessionCommand, command_id)
        assert row.output == "original" + "结" * 1024
    async with sessions.begin() as db:
        repo = SessionCommandRepository(db)
        scope = run.uid, "app-a", run.thread_id
        [visible] = await repo.list(*scope)
        assert visible["command_id"] == command_id
        assert visible["output"] == "结" * 1024 and visible["truncated"]
        original = await repo.get_result(*scope, command_id)
        assert original.output == "结" * 1024 and original.truncated


async def test_foreground_settlement_requires_a_registered_command(sessions):
    """缺少启动许可时明确失败。"""
    async with sessions.begin() as db:
        with pytest.raises(RuntimeError, match="前台命令许可记录不存在"):
            await SessionCommandRepository(db).settle_foreground("a" * 32, "owner", None)


async def test_detached_command_records_unknown_on_thread_failure(sessions):
    """无法取得后台执行的退出事实时，观察者立刻保存未知结局。"""
    original = await start_input_run(sessions)
    command_id = "a" * 32
    run = run_commands.RunCommands(
        run_id=original.id, worker_id="owner", turn_id=original.turn_id, thread_id=original.thread_id, uid=original.uid, app_id=None
    )
    async with sessions.begin() as db:
        await SessionCommandRepository(db).register(*run.scope, command_id, run.run_id, run.owner, "exit 7", 60)
        row = await db.get(SessionCommand, command_id)
        row.detached, row.status = True, "running"

    def fail():
        """让执行线程在交接后抛出异常。"""
        raise ValueError("没有得到退出码")

    execution = asyncio.create_task(asyncio.to_thread(fail))
    await run._observe(execution, command_id, threading.Event())

    async with sessions() as oracle:
        row = await oracle.get(SessionCommand, command_id)
        assert row.status == "unknown" and row.exit_code is None and row.output == ""


async def test_revoked_command_observes_late_execution_error(sessions, monkeypatch):
    """前台撤回许可后，工作线程迟到的异常仍被领取。"""
    original = await start_input_run(sessions)
    run = run_commands.RunCommands(
        run_id=original.id, worker_id="owner", turn_id=original.turn_id, thread_id=original.thread_id, uid=original.uid, app_id=None
    )
    release = threading.Event()
    reported = asyncio.Event()

    def execute(command, timeout, command_id, cancelled):
        """执行器在软窗口关闭之后才返回异常。"""
        assert release.wait(10) and cancelled.is_set()
        raise ValueError("模拟迟到的执行器故障")

    def report(task):
        """接受由生产清理路径交付的原任务结果。"""
        assert isinstance(task.exception(), ValueError)
        reported.set()

    monkeypatch.setattr(run_commands, "COMMAND_WAIT_SECONDS", 0)
    monkeypatch.setattr(run_commands, "_report_execution_failure", report)
    backend = SimpleNamespace(command_timeout_seconds=60, execute_model_command=execute)
    try:
        command_id, result = await run.execute("message", "call", "exit 7", None, backend)
        assert result.status == "not_started"
        async with sessions() as db:
            assert (await db.get(SessionCommand, command_id)).status == "not_started"
    finally:
        release.set()
    await asyncio.wait_for(reported.wait(), timeout=5)


@pytest.mark.parametrize("first", ["window", "executor", "run_ended", "foreground_failure", "foreground_lost_result"])
async def test_executor_and_soft_window_claim_the_same_row(sessions, monkeypatch, first):
    """执行器领取、30 秒交接和前台收尾从同一条许可判断命令是否启动。"""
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
    admitted = first in {"executor", "foreground_lost_result"}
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
            assert (await SessionCommandRepository(db).settle_foreground(command_id, "owner", None)).status == "not_started"
        assert not await late
    elif first in {"foreground_failure", "foreground_lost_result"}:
        async with sessions.begin() as db:
            result = await SessionCommandRepository(db).settle_foreground(command_id, "owner", CommandResult("unknown"))
            assert result.status == ("unknown" if admitted else "not_started")
        assert not claim()
    elif admitted:
        async with sessions.begin() as db:
            assert (await SessionCommandRepository(db).settle_foreground(command_id, "owner", None)).status == "running"
        assert not claim()
    async with sessions.begin() as db:
        old = await db.get(AgentRun, run.id)
        old.status = "completed"
        old.worker_id = old.lease_expires_at = None
    assert not claim()
    async with sessions() as oracle:
        row = await oracle.get(SessionCommand, command_id)
        assert row.detached is (first == "executor")
        assert row.status == {
            "executor": "running",
            "window": "not_started",
            "run_ended": "starting",
            "foreground_failure": "not_started",
            "foreground_lost_result": "unknown",
        }[first]
        assert (command_id in await SessionCommandRepository(oracle).launched_ids(run.id)) is admitted


async def test_same_checkpoint_call_stays_claimed_after_resume(sessions, monkeypatch):
    """原工具调用只执行一次，接续轮使用不同模型消息时可以重新调用工具。"""
    from sqlalchemy import text

    from yuxi.modules.agents.repositories.runs import AgentRunRepository
    from yuxi.modules.agents.repositories.sandbox import SandboxRepository
    from yuxi.modules.agents.runtime.sandbox.run_commands import RunCommands
    from yuxi.modules.agents.services.run_lifecycle import complete_run_runtime_cleanup

    run = await start_input_run(sessions)
    scope = {"thread_id": run.thread_id, "turn_id": run.turn_id, "uid": run.uid, "app_id": run.app_id}
    launches = []
    async with sessions() as db:
        schema = await db.scalar(text("select current_schema()"))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    executor = SandboxRepository()
    attempt = run.id, "owner"

    def execute(command, timeout, command_id, cancelled):
        """按实际领取协议进入执行器，再模拟 shell 的退出结果。"""
        with executor.connect() as connection:
            assert executor.claim_model_launch(connection, run.uid, *attempt, command_id, command, timeout)
        launches.append(command_id)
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
    attempt = resumed.id, "new-owner"
    continuation = RunCommands(run_id=resumed.id, worker_id="new-owner", **scope)
    same, replay = await continuation.execute("original-message", "same-call", "printf once", None, backend)
    assert original is None and same == launches[0] and replay.status == "exited" and replay.exit_code == 0
    assert replay == await continuation.wait(same)
    assert replay.output == "printf once"
    newer, result = await continuation.execute("next-message", "same-call", "printf other", None, backend)
    assert result.exit_code == 0 and newer is None
    assert len(launches) == len(set(launches)) == 2
    async with sessions() as db:
        for identity in launches:
            row = await db.get(SessionCommand, identity)
            assert row.status == "exited" and not row.detached and row.command == ""


async def test_execute_replay_reads_detached_terminal_without_launch(sessions):
    """已交接的调用重放时按身份读同一条终态，即使执行器已经不可用。"""
    run = await start_input_run(sessions)
    commands = run_commands.RunCommands(
        run_id=run.id, worker_id="owner", turn_id=run.turn_id, thread_id=run.thread_id, uid=run.uid, app_id=None
    )
    identity = commands.command_id("model", "call")
    async with sessions.begin() as db:
        repo = SessionCommandRepository(db)
        await repo.register(*commands.scope, identity, run.id, "owner", "exit 7", 120)
        row = await db.get(SessionCommand, identity)
        row.status = "running"
        row.detached = True
        await db.flush()
        await repo.observe(identity, "owner", CommandResult("exited", "x" * 2048 + "failed", 7))

    persisted_id, replay = await commands.execute("model", "call", "exit 7", 120, None)
    assert persisted_id == identity
    assert replay.status == "exited" and replay.exit_code == 7 and replay.truncated
    assert replay.output == "x" * 1018 + "failed"
    assert replay == await commands.wait(identity)
