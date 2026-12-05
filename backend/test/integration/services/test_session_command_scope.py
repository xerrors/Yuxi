"""对话命令的访问边界在真实 PostgreSQL 上成立。"""

import asyncio
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test.integration.services.agent_input_fixtures import sessions as sessions
from test.integration.services.agent_input_fixtures import start_input_run
from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.modules.agents.repositories import session_commands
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

    monkeypatch.setattr(session_commands, "COMMAND_CLAIM_WINDOW_SECONDS", 0)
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


@pytest.mark.parametrize("first", ["window", "expired", "executor", "run_ended", "foreground_failure", "foreground_lost_result"])
async def test_executor_and_soft_window_claim_the_same_row(sessions, monkeypatch, first):
    """执行器领取、接手窗口截止和前台收尾读同一条许可。"""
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
    elif first == "expired":
        async with sessions.begin() as db:
            row = await db.get(SessionCommand, command_id)
            row.started_at -= timedelta(seconds=31)
        assert not claim()
        async with sessions.begin() as db:
            assert (await SessionCommandRepository(db).settle_foreground(command_id, "owner", None)).status == "not_started"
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
        assert (
            row.status
            == {
                "executor": "running",
                "window": "not_started",
                "expired": "not_started",
                "run_ended": "starting",
                "foreground_failure": "not_started",
                "foreground_lost_result": "unknown",
            }[first]
        )
        assert (command_id in await SessionCommandRepository(oracle).launched_ids(run.id)) is admitted


async def test_delayed_claim_starts_its_own_foreground_window(sessions, monkeypatch):
    """接手接近原许可截止时，仍可等结果并把同一执行交给后台。"""
    from sqlalchemy import text

    from yuxi.modules.agents.repositories.sandbox import SandboxRepository

    original = await start_input_run(sessions)
    run = run_commands.RunCommands(
        run_id=original.id, worker_id="owner", turn_id=original.turn_id, thread_id=original.thread_id, uid=original.uid, app_id=None
    )
    async with sessions() as db:
        schema = await db.scalar(text("select current_schema()"))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    release = threading.Event()
    executor = SandboxRepository()
    claimed_at = []

    def execute(command, timeout, command_id, cancelled):
        """移动登记时刻来模拟冷启动，不缩短生产接手期限。"""
        with executor.connect() as connection:
            connection.execute("UPDATE session_commands SET started_at=clock_timestamp()-interval '29 seconds' WHERE id=%s", (command_id,))
            assert executor.claim_model_launch(connection, run.scope[0], run.run_id, run.owner, command_id, command, timeout)
        claimed_at.append(time.monotonic())
        assert release.wait(8) and not cancelled.is_set()
        return CommandResult("exited", "original", 7)

    backend = SimpleNamespace(command_timeout_seconds=60, execute_model_command=execute)
    try:
        command_id, result = await asyncio.wait_for(run.execute("message", "call", "exit 7", None, backend, wait_seconds=2), timeout=6)
        assert result.status == "running"
        assert time.monotonic() - claimed_at[0] >= 1.5
        async with sessions() as db:
            row = await db.get(SessionCommand, command_id)
            assert row.detached and row.status == "running"
        assert (await run.wait(command_id, wait_seconds=1)).status == "running"
    finally:
        release.set()
    assert await run.wait(command_id, wait_seconds=5) == CommandResult("exited", "original", 7, result_tail="original")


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
    repeated = await continuation.wait(same)
    assert repeated.output == "" and repeated.result_tail == "printf once" and repeated.exit_code == 0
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
    repeated = await commands.wait(identity)
    assert repeated.output == "" and repeated.result_tail.endswith("failed") and repeated.exit_code == 7


async def test_live_output_offsets_survive_overflow_concurrent_reads_and_retries(sessions, monkeypatch):
    """相同字符和跨帧 UTF-8 按位置读取；并发读取只分配一次，查询列表不移动游标。"""
    from sqlalchemy import text

    from yuxi.modules.agents.repositories.sandbox import SandboxRepository

    run = await start_input_run(sessions)
    scope = run.uid, run.app_id, run.thread_id
    identity = "d" * 32
    async with sessions.begin() as db:
        schema = await db.scalar(text("select current_schema()"))
        await SessionCommandRepository(db).register(*scope, identity, run.id, "owner", "stream", 30)
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    executor = SandboxRepository()
    with executor.connect() as conn:
        assert executor.claim_model_launch(conn, run.uid, run.id, "owner", identity, "stream", 30)
    commands = run_commands.RunCommands(
        run_id=run.id, worker_id="owner", turn_id=run.turn_id, thread_id=run.thread_id, uid=run.uid, app_id=run.app_id
    )
    with executor.command_output(run.uid, run.id, "owner", identity) as publish:
        char = "新".encode()
        publish(char[:1])
        publish(char[1:])
        async with sessions.begin() as db:
            first = await SessionCommandRepository(db).settle_foreground(identity, "owner", None)
            assert first.output == "新" and first.status == "running"
        publish(char * 1100)
        async with sessions.begin() as db:
            repo = SessionCommandRepository(db)
            assert (await repo.list(*scope))[0]["output"] == "新" * 1024
            with pytest.raises(ResourceNotFoundError):
                await repo.read_new_output("another-user", *scope[1:], identity, "other")

        async def read(key):
            """独立事务模拟不同 Run 的工具读取。"""
            async with sessions.begin() as db:
                return await SessionCommandRepository(db).read_new_output(*scope, identity, ("message", key))

        results = await asyncio.gather(read("one"), read("two"))
        assert sorted(len(r.output) for r in results) == [0, 1024]
        assert sorted(r.truncated for r in results) == [False, True]
        publish(b"end")
        delivered = await read("three")
        assert delivered.output == "end" and not delivered.truncated
        assert await read("three") == delivered
        assert (await read("four")).output == ""
        assert (await read("three")) == delivered
        publish(b"1")
        assert (await commands.wait(identity, 1, "first-model-message", "call")).output == "1"
        publish(b"2")
        assert (await commands.wait(identity, 1, "next-model-message", "call")).output == "2"
    async with sessions.begin() as db:
        await SessionCommandRepository(db).observe(identity, "owner", CommandResult("unknown"))
    terminal = await read("five")
    assert terminal.status == "unknown" and terminal.output == "" and terminal.result_tail.endswith("end12")
