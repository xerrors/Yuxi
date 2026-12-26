"""真实 PostgreSQL 验证启动许可、命令作用域和运行清理。"""

import asyncio
import os
import uuid
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psycopg
import pytest
from psycopg.rows import dict_row
from sqlalchemy import select, text

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.services.agent_input_fixtures import sessions as sessions
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.modules.agents.models.definitions import AgentEnv
from yuxi.modules.agents.models.runs import AgentRun, AgentRunAttempt
from yuxi.modules.agents.models.session_commands import SessionCommand
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.session_commands import (
    SessionCommandRepository,
)
from yuxi.modules.agents.runtime import run_commands
from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.agents.services import run_lifecycle, runner, turns
from yuxi.modules.agents.services.cooperation import control_tree
from yuxi.modules.sandbox.command_result import CommandReceipt, OutputSnapshot
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.managed_process import ProcessProbeResult
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.sandbox.repositories.executions import ExecutionRepository
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.services.projects import delete_project_view
from yuxi.sandbox_runner import commands as consumer
from yuxi.sandbox_runner.commands import SandboxCommandRunner
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
COMMAND_ID = "b" * 32
WORKDIR = "projects/input-project"


@pytest.fixture
async def connect(sessions, monkeypatch):
    """让同步 Runner 与异步 Worker 在同一隔离 Schema 读写。"""
    async with sessions() as db:
        schema = await db.scalar(text("select current_schema()"))

    def open_connection():
        """给本测试连接指定搜索路径并标记锁等待。"""
        return psycopg.connect(
            postgres_conninfo(os.environ["POSTGRES_URL"]),
            autocommit=True,
            row_factory=dict_row,
            application_name=schema,
            options=f"-c search_path={schema} -c statement_timeout=5000",
        )

    monkeypatch.setattr(SandboxRepository, "connect", staticmethod(open_connection))
    return open_connection


@pytest.fixture
async def runtime(sessions, connect):
    """创建一个有租约的 Run 和执行该命令的 Runner 仓储。"""
    run = await start_input_run(sessions)
    return run, (run.uid, run.app_id, run.thread_id), ExecutionRepository(connect)


async def test_container_activity_spans_preparation_and_uses_exact_container(sessions, runtime):
    """未接手许可保护准备中的环境，结束后只给原容器留下空闲时钟。"""
    run, _, executor = runtime
    activity = SandboxRepository().container_activity
    assert activity("original", thread_id=run.thread_id) == (False, None)
    async with sessions.begin() as db:
        assert await register(db, runtime)
    assert activity("original", thread_id=run.thread_id) == (True, None)
    assert activity("original") == (False, None)
    candidate = find_candidate(executor, COMMAND_ID)
    assert candidate.identity.environment_key == run.thread_id
    assert executor.claim(candidate, {"backend": "container", "container_id": "original"})
    active, claimed_at = activity("original", thread_id=run.thread_id)
    assert active and claimed_at is not None
    assert activity("original") == (True, claimed_at)
    assert activity("replacement", thread_id=run.thread_id) == (False, None)
    assert executor.finish(COMMAND_ID, ProcessProbeResult("exited", 0), OutputSnapshot())
    active, finished_at = activity("original", thread_id=run.thread_id)
    assert not active and finished_at >= claimed_at


async def test_runner_batches_candidates_with_persisted_workdir(sessions, runtime):
    """批量发现按登记顺序读取持久 Workdir，用户环境仍在准备时读取。"""
    run, _scope, executor = runtime
    first_id = "c" * 32
    async with sessions.begin() as db:
        assert await register(db, runtime, first_id)
        assert await register(db, runtime)
        (await db.get(SessionCommand, first_id)).started_at -= timedelta(seconds=1)

    assert [row.identity.command_id for row in executor.pending_candidates(2, exclude=[])] == [first_id, COMMAND_ID]
    [first] = executor.pending_candidates(1, exclude=[])
    assert first.identity.command_id == first_id
    [candidate] = executor.pending_candidates(1, exclude=[first_id])
    assert (candidate.identity.command_id, candidate.workdir, candidate.envs) == (COMMAND_ID, WORKDIR, {})

    async with sessions.begin() as db:
        db.add(AgentEnv(uid=run.uid, env={"AFTER": "new value"}))
        (await db.get(Project, "input-project")).workdir_path = "projects/renamed"
    assert not executor.claim(replace(candidate, workdir="projects/renamed"), {})
    [candidate] = executor.pending_candidates(1, exclude=[first_id])
    assert (candidate.identity.command_id, candidate.workdir, candidate.envs) == (COMMAND_ID, WORKDIR, {"AFTER": "new value"})
    assert executor.claim(candidate, {})


async def test_finishing_cube_command_updates_idle_clock(sessions, runtime, connect):
    """命令终态与 VM 空闲起点一起提交或回滚。"""
    run, _, _ = runtime
    sandbox = SandboxRepository()
    cube = CubeSandboxProvider(repository=sandbox)
    rollback = True

    def record_release(connection, uid, resource, observed_at):
        cube.record_command_release(connection, uid, resource, observed_at)
        if rollback:
            raise RuntimeError("模拟结算中断")

    executor = ExecutionRepository(connect, on_released=record_release)
    before = utc_now() - timedelta(minutes=10)
    async with sessions.begin() as db:
        db.add(
            UserSandbox(
                uid=run.uid,
                generation=1,
                sandbox_id="original",
                state="running",
                operation_id="original-start",
                traffic_token="",
                envd_token="",
                last_active_at=before,
            )
        )
        assert await register(db, runtime)
    assert executor.claim(find_candidate(executor, COMMAND_ID), {"backend": "cube", "generation": 1, "cube_id": "original"})
    with pytest.raises(RuntimeError, match="模拟结算中断"):
        executor.finish(COMMAND_ID, ProcessProbeResult("exited", 0), OutputSnapshot())
    async with sessions() as db:
        assert (await db.get(UserSandbox, run.uid)).last_active_at == before
        command = await db.get(SessionCommand, COMMAND_ID)
        assert command.status == "running" and command.cleanup_pending

    rollback = False
    with sandbox.user_lock(run.uid) as connection, connection.transaction():
        stale = sandbox.environment(connection, run.uid)
        executor.register_request("independent", run.uid, 30)
        assert executor.finish(COMMAND_ID, ProcessProbeResult("exited", 0), OutputSnapshot())
        latest = sandbox.environment(connection, run.uid)["last_active_at"]
        sandbox.save_environment(connection, stale)
        assert sandbox.environment(connection, run.uid)["last_active_at"] == latest
        executor.discard_request("independent")
        assert sandbox.environment(connection, run.uid)["last_active_at"] == latest
    async with sessions() as db:
        row = await db.get(UserSandbox, run.uid)
        command = await db.get(SessionCommand, COMMAND_ID)
        assert row.last_active_at == command.observed_at > before
        assert command.status == "exited" and not command.cleanup_pending


async def test_registration_replays_existing_command_after_lease_expiry(sessions, runtime):
    """重复登记复用原编号；租约失效时，仍能重放已有结果。"""
    run, _scope, _executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
        started = (await db.get(SessionCommand, COMMAND_ID)).started_at
    async with sessions.begin() as db:
        assert not await register(db, runtime)
        assert (await db.get(SessionCommand, COMMAND_ID)).started_at == started

    # 失去租约后，已登记的调用仍可读取，但不能借重放创建新命令。
    async with sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        current.lease_expires_at -= timedelta(days=1)
    async with sessions.begin() as db:
        assert not await register(db, runtime)
        with pytest.raises(ValueError, match="仍持有租约"):
            await register(db, runtime, "c" * 32)


async def test_expiring_permit_excludes_replay_waiting_on_command_lock(sessions, runtime):
    """领取在命令锁上等待时已过期，结算后不再是待领取候选。"""
    _, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    [candidate] = executor.pending_candidates(10, exclude=[])
    assert candidate.identity.command_id == COMMAND_ID
    async with sessions.begin() as db:
        await db.scalar(select(SessionCommand.id).where(SessionCommand.id == COMMAND_ID).with_for_update())
        late = asyncio.create_task(asyncio.to_thread(executor.claim, candidate, {}))
        async with asyncio.timeout(4):
            while True:
                async with sessions() as oracle:
                    if await oracle.scalar(
                        text("SELECT 1 FROM pg_stat_activity WHERE application_name=current_schema() AND wait_event_type='Lock'")
                    ):
                        break
                await asyncio.sleep(0.05)
        row = await db.get(SessionCommand, COMMAND_ID)
        row.started_at -= timedelta(seconds=31)
        await db.flush()
        assert (await SessionCommandRepository(db).expire_start(*scope, COMMAND_ID)).status == "not_started"
    assert not await late
    assert executor.pending_candidates(10, exclude=[]) == []
    async with sessions() as db:
        assert (await db.get(SessionCommand, COMMAND_ID)).claimed_at is None


async def test_runner_expires_only_unlocked_stale_permits(sessions, runtime):
    """巡检跳过持锁的命令，解锁后批量结算过期许可，不影响新许可。"""
    _, _scope, executor = runtime
    stale = {"a" * 32, "c" * 32}
    async with sessions.begin() as db:
        for identity in stale:
            await register(db, runtime, identity)
            row = await db.get(SessionCommand, identity)
            row.started_at -= timedelta(seconds=31)
        await register(db, runtime)
    async with sessions.begin() as db:
        await db.execute(select(SessionCommand.id).where(SessionCommand.id.in_(stale)).with_for_update())
        executor.expire_starting(limit=10)
        for identity in stale:
            assert (await db.get(SessionCommand, identity)).status == "starting"
    executor.expire_starting(limit=10)
    assert [row.identity.command_id for row in executor.pending_candidates(10, exclude=[])] == [COMMAND_ID]
    async with sessions() as db:
        for identity in stale:
            assert (await db.get(SessionCommand, identity)).status == "not_started"


async def test_claim_persists_output_and_independent_cursors(sessions, runtime, connect):
    """一次领取、两个读者分别读取 UTF-8 窗口，并保留自然退出码。"""
    run, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
        (await db.get(SessionCommand, COMMAND_ID)).started_at -= timedelta(seconds=25)
    candidate = find_candidate(executor, COMMAND_ID)
    assert executor.claim(candidate, {})
    assert not ExecutionRepository(connect).claim(candidate, {})
    executor.publish_output(COMMAND_ID, OutputSnapshot(6, "中文尾"))

    async with sessions() as db:
        with pytest.raises(ValueError, match="仍持有租约"):
            await SessionCommandRepository(db).stop(*scope, COMMAND_ID, run_id=run.id, owner="replaced-owner")

    async def read(cursor):
        """每个读者使用独立事务和游标。"""
        async with sessions() as db:
            row, now = await SessionCommandRepository(db).get_with_clock(*scope, COMMAND_ID)
            assert 24 < (now - row.started_at).total_seconds() < 31
            assert (now - row.claimed_at).total_seconds() < 5
            return CommandReceipt.read(row, cursor)

    first, second = await asyncio.gather(read(0), read(4))
    assert (first.output, first.next_cursor, first.truncated) == ("中文尾", 6, True)
    assert (second.output, second.next_cursor, second.truncated) == ("文尾", 6, False)
    assert await read(0) == first

    assert executor.finish(COMMAND_ID, ProcessProbeResult("exited", exit_code=124), OutputSnapshot(9, "中文尾end"))
    async with sessions() as db:
        repo = SessionCommandRepository(db)
        row = await db.get(SessionCommand, COMMAND_ID)
        assert (row.status, row.exit_code, row.output) == ("exited", 124, "中文尾end")
        with pytest.raises(ResourceNotFoundError, match="命令不可用"):
            await repo.stop(scope[0], "another-app", scope[2], COMMAND_ID, run_id=run.id, owner="owner")
        await db.refresh(row)
        assert row.cancel_requested_at is None


async def test_waiting_cancel_keeps_running_command(sessions, runtime, monkeypatch):
    """取消等待中的 Turn 只清理 Agent 等待点，命令继续且无需 Runner 确认。"""
    run, _scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    assert executor.claim(find_candidate(executor, COMMAND_ID), {})
    async with sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        await run_lifecycle.settle_run(
            db=db,
            run=current,
            worker_id="owner",
            status="interrupted",
            token_usage=None,
            waitpoint={"id": "wait", "kind": "answer", "run_id": run.id},
        )

    monkeypatch.setattr(run_lifecycle, "_clear_waitpoint_checkpoint", AsyncMock())
    async with sessions() as db:
        await turns.cancel_turn(db=db, scope=SCOPE, thread_id=run.thread_id, turn_id=run.turn_id, idempotency_key="cancel-waiting")
    async with sessions() as db:
        assert (await db.get(AgentTurn, run.turn_id)).status == "cancelled"
        assert (await db.get(AgentRun, run.id)).status == "interrupted"
        command = await db.get(SessionCommand, COMMAND_ID)
        assert (command.status, command.cancel_requested_at) == ("running", None)


@pytest.mark.parametrize("stop_tree", [False, True], ids=["turn", "tree"])
async def test_run_stop_leaves_submitted_commands_for_runner(sessions, runtime, stop_tree):
    """停止本轮或整树可完成 Agent 收尾；已提交的两种许可均由 Runner 继续处理。"""
    run, _, executor = runtime
    pending = "c" * 32
    async with sessions.begin() as db:
        assert await register(db, runtime)
        assert await register(db, runtime, pending)
    assert executor.claim(find_candidate(executor, COMMAND_ID), {})

    async with sessions() as db:
        if stop_tree:
            await control_tree(db=db, scope=SCOPE, thread_id=run.thread_id, idempotency_key="stop-tree", stopped=True)
        else:
            await turns.cancel_turn(db=db, scope=SCOPE, thread_id=run.thread_id, turn_id=run.turn_id, idempotency_key="stop-turn")
    async with sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        await run_lifecycle.settle_run(db=db, run=current, worker_id="owner", status="cancelled", token_usage=None)
    async with sessions() as db:
        assert (await db.get(AgentTurn, run.turn_id)).status == "cancelled"
        assert not (await db.get(AgentRun, run.id)).runtime_cleanup_pending
        running_command = await db.get(SessionCommand, COMMAND_ID)
        waiting_command = await db.get(SessionCommand, pending)
        assert (running_command.status, running_command.cancel_requested_at) == ("running", None)
        assert (waiting_command.status, waiting_command.cancel_requested_at) == ("starting", None)
    assert executor.claim(find_candidate(executor, pending), {})
    assert executor.finish(pending, ProcessProbeResult("exited", 0), OutputSnapshot())


async def test_expired_run_lease_leaves_sandbox_permit_claimable(sessions, runtime):
    """Worker 失联由 Agent 结算，已经提交的命令仍由 Runner 接手。"""
    run, _, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
        current = await db.get(AgentRun, run.id)
        current.lease_expires_at = utc_now() - timedelta(seconds=1)

    async with sessions.begin() as db:
        expired = await run_lifecycle.reconcile_expired_run(db, run_id=run.id)
        assert (expired.status, expired.error_type, expired.runtime_cleanup_pending) == ("failed", "worker_lease_expired", False)

    assert executor.claim(find_candidate(executor, COMMAND_ID), {})
    assert executor.heartbeat([COMMAND_ID]) == {COMMAND_ID: False}


async def test_wait_reads_result_after_origin_run_ends(sessions, runtime, monkeypatch):
    """Run 已结束时，原命令仍能领取并把结果交给等待者。"""
    run, _, executor = runtime
    command_id = uuid.uuid4().hex
    async with sessions.begin() as db:
        assert await register(db, runtime, command_id)

    waiting = asyncio.Event()

    get_with_clock = SessionCommandRepository.get_with_clock

    async def observe_read(self, *args, **kwargs):
        """在工具已看到 starting 后让独立事务结算 Run。"""
        result = await get_with_clock(self, *args, **kwargs)
        if result[0].status == "starting":
            waiting.set()
        return result

    monkeypatch.setattr(SessionCommandRepository, "get_with_clock", observe_read)
    commands = run_commands.RunCommands(
        SimpleNamespace(
            run_id=run.id,
            worker_id=run.worker_id,
            turn_id=run.turn_id,
            thread_id=run.thread_id,
            actor_scope=SimpleNamespace(uid=run.uid, app_id=run.app_id),
        )
    )
    async with asyncio.TaskGroup() as tasks:
        result = tasks.create_task(commands.wait(command_id, wait_seconds=30, cursor=0))
        await asyncio.wait_for(waiting.wait(), 5)
        async with sessions.begin() as db:
            _, changed = await AgentRunRepository(db).set_terminal_status(run.id, status="interrupted", worker_id=run.worker_id)
            assert changed
        assert executor.claim(find_candidate(executor, command_id), {})
        assert executor.finish(command_id, ProcessProbeResult("exited", 0), OutputSnapshot())
        receipt = await asyncio.wait_for(result, 5)
    assert (receipt.status, receipt.exit_code, receipt.cancel_requested) == ("exited", 0, False)


@pytest.mark.parametrize("submit_command", [False, True])
async def test_connection_failure_settles_run_without_replaying(sessions, connect, monkeypatch, submit_command):
    """连接失败直接结算 Run，已提交的命令仍可由 Runner 领取。"""
    run = await start_input_run(sessions, running=False)
    scope = (run.uid, run.app_id, run.thread_id)

    async def stream_with_transient_failure(**kwargs):
        """从模型流注入临时连接错误，保留已提交的沙盒工作。"""
        if submit_command:
            async with sessions.begin() as db:
                assert await SessionCommandRepository(db).register(*scope, COMMAND_ID, run.id, kwargs["meta"]["worker_id"], "echo once", 60)
        raise ConnectionError("transient connection failure")
        yield

    prepared = SimpleNamespace(
        context=BaseContext(
            model="test:chat",
            tool_approval_mode="default",
            runtime_scope_id=run.thread_id,
            workdir_relative_path=WORKDIR,
            workdir_path=f"/home/user/workspace/{WORKDIR}",
        )
    )
    monkeypatch.setattr(runner, "prepare_and_record_run_execution", AsyncMock(return_value=prepared))
    monkeypatch.setattr(runner, "start_session_title", lambda **_: None)
    monkeypatch.setattr(runner, "get_agent_state_view", AsyncMock(return_value={"agent_state": None}))
    monkeypatch.setattr(runner, "stream_agent_execution", stream_with_transient_failure)

    await runner.process_agent_run({"job_try": 1}, run.id)
    await runner.process_agent_run({"job_try": 2}, run.id)

    async with sessions() as db:
        current = await db.get(AgentRun, run.id)
        command = await db.get(SessionCommand, COMMAND_ID)
        (attempt,) = (await db.scalars(select(AgentRunAttempt).where(AgentRunAttempt.run_id == run.id))).all()
        assert (current.status, current.error_type, current.error_message) == ("failed", "worker_error", "transient connection failure")
        assert (attempt.attempt_no, attempt.outcome) == (1, "failed")
        assert current.worker_id is None and not current.runtime_cleanup_pending
        assert (await db.get(AgentTurn, run.turn_id)).status == "failed"
        if submit_command:
            assert (command.status, command.cancel_requested_at) == ("starting", None)
        else:
            assert command is None
    if submit_command:
        executor = ExecutionRepository(connect)
        assert executor.claim(find_candidate(executor, COMMAND_ID), {})


async def test_failed_preparation_does_not_block_next_command(sessions, runtime, monkeypatch):
    """唯一执行槽遇到准备失败时，结清原许可并继续领取下一条。"""
    _run, _scope, executor = runtime
    next_id = "c" * 32
    async with sessions.begin() as db:
        assert await register(db, runtime)
        assert await register(db, runtime, next_id)

    def prepare(request, ref):
        """首条命令的执行环境无法准备。"""
        if request.identity.command_id == COMMAND_ID:
            raise OSError("workspace unavailable")
        return {"backend": "container", "container_id": "original", "exec_id": "exec", "ref": ref}

    def execute(request, _resource, observe, claim, _started):
        """后续命令成功领取并产出结果。"""
        assert request.identity.command_id == next_id
        assert claim()
        observe(b"next")
        return 0

    backend = SimpleNamespace(
        prepare_managed=prepare,
        execute_managed=execute,
        probe_managed=lambda *_: ProcessProbeResult("exited", 0),
        release_managed=Mock(),
    )
    runner = SandboxCommandRunner(backend, executor, max_jobs=1)
    async with consumer.sandbox_consumer(runner, readiness_probe=lambda: None):
        succeeded = await wait_for_command(sessions, lambda row: row.status == "exited", command_id=next_id)
        assert (succeeded.output, succeeded.exit_code) == ("next", 0)
        async with sessions() as db:
            failed = await db.get(SessionCommand, COMMAND_ID)
            assert failed.status == "not_started" and failed.claimed_at is None


@pytest.mark.parametrize("isolation_fails", [False, True], ids=["isolated", "cleanup-pending"])
async def test_stop_settles_while_output_stream_is_blocked(sessions, runtime, isolation_fails, monkeypatch):
    """从 PostgreSQL 发现命令，执行槽占满时仍可停止并保留输出。"""
    run, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)

    release_stream = Event()
    stream_finished = Event()
    stop_probed = Event()
    isolated = []

    def execute(_request, _resource, observe, claim, _started):
        """领取并发送一段输出，随后阻塞在执行后端。"""
        assert claim()
        observe(b"kept")
        release_stream.wait()
        observe(b" late")
        stream_finished.set()
        return 3

    def probe(_identity, _resource, mode):
        """覆盖停止探针卡住和持续报告运行中两种情况。"""
        if mode == "cancelled":
            stop_probed.set()
        if not isolation_fails:
            release_stream.wait()
            return ProcessProbeResult("exited", 3)
        return ProcessProbeResult("running")

    def isolate(identity, resource):
        """记录被隔离的原命令资源，注入隔离失败。"""
        isolated.append((identity.command_id, resource))
        if isolation_fails:
            raise OSError("isolation unavailable")
        return ProcessProbeResult("unknown")

    backend = SimpleNamespace(
        prepare_managed=lambda _request, ref: {"backend": "container", "container_id": "original", "exec_id": "exec", "ref": ref},
        execute_managed=execute,
        probe_managed=probe,
        isolate_managed=isolate,
        release_managed=Mock(),
    )
    runner = SandboxCommandRunner(backend, executor, max_jobs=1)
    async with consumer.sandbox_consumer(runner, readiness_probe=lambda: None):
        try:
            running = await wait_for_command(sessions, lambda row: row.output == "kept")
            assert running.status == "running" and running.claimed_at is not None
            async with sessions.begin() as db:
                row = await SessionCommandRepository(db).stop(*scope, COMMAND_ID, run_id=run.id, owner="owner")
                assert row.cancel_requested_at is not None

            stopped = await wait_for_command(sessions, lambda row: row.status != "running")
            assert not stream_finished.is_set()
            assert stop_probed.is_set()
            assert isolated == [(COMMAND_ID, running.process_ref)]
            assert (stopped.status, stopped.exit_code, stopped.cleanup_pending) == ("unknown", None, isolation_fails)
            receipt = CommandReceipt.read(stopped, 0)
            assert receipt.cancel_requested and receipt.output_incomplete and not receipt.truncated
            assert (receipt.output, receipt.next_cursor) == ("kept", 4)

            release_stream.set()
            assert await asyncio.to_thread(stream_finished.wait, 5)
            async with sessions() as db:
                row = await db.get(SessionCommand, COMMAND_ID)
                assert CommandReceipt.read(row, 0) == receipt
                assert row.cleanup_pending is isolation_fails
        finally:
            release_stream.set()


async def test_runner_recovery_marks_output_incomplete_with_trusted_exit(sessions, runtime, connect):
    """失联接管保留已发布窗口和真实退出码，并让旧执行器失去写权。"""
    _run, _scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    reference = {"backend": "container", "container_id": "original", "exec_id": "exec", "ref": COMMAND_ID}
    assert executor.claim(find_candidate(executor, COMMAND_ID), reference)
    executor.publish_output(COMMAND_ID, OutputSnapshot(10, "kept"))
    async with sessions.begin() as db:
        row = await db.get(SessionCommand, COMMAND_ID)
        row.observed_at -= timedelta(seconds=31)

    probe_started = Event()
    release_probe = Event()

    def probe(identity, resource, _mode):
        """暂停对原资源的探测，使旧执行器在接手后、终态前尝试写入。"""
        assert (identity.command_id, resource) == (COMMAND_ID, reference)
        probe_started.set()
        release_probe.wait()
        return ProcessProbeResult("exited", 7)

    backend = SimpleNamespace(probe_managed=probe, release_managed=Mock())
    runner = SandboxCommandRunner(backend, ExecutionRepository(connect), max_jobs=1)
    try:
        await runner.maintain()
        assert await asyncio.to_thread(probe_started.wait, 5)
        executor.publish_output(COMMAND_ID, OutputSnapshot(14, "late data"))
        assert not executor.finish(COMMAND_ID, ProcessProbeResult("exited", 0), OutputSnapshot())

        release_probe.set()
        row = await wait_for_command(sessions, lambda row: row.status != "running")
        first = CommandReceipt.read(row, 0)
        assert (first.status, first.exit_code, first.output, first.next_cursor) == ("exited", 7, "kept", 10)
        assert first.output_incomplete and first.truncated and not row.cleanup_pending

        tail = CommandReceipt.read(row, first.next_cursor)
        assert (tail.output, tail.next_cursor) == ("", 10)
        assert tail.output_incomplete and not tail.truncated
    finally:
        release_probe.set()
        await runner.close()


async def test_recovery_fences_old_executor_and_retains_unconfirmed_resources(sessions, runtime, connect):
    """执行器失联后只转移清理责任，旧执行器不能覆盖保留输出或结果。"""
    run, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    reference = {"backend": "container", "container_id": "original", "exec_id": "exec", "ref": COMMAND_ID}
    assert executor.claim(find_candidate(executor, COMMAND_ID), reference)
    executor.publish_output(COMMAND_ID, OutputSnapshot(4, "kept"))
    async with sessions.begin() as db:
        row = await db.get(SessionCommand, COMMAND_ID)
        row.observed_at -= timedelta(seconds=31)

    sandbox = SandboxRepository()
    replacement = ExecutionRepository(connect)
    [recovered] = replacement.recover(1)
    assert recovered["process_ref"] == reference
    assert find_candidate(executor, COMMAND_ID) is None
    assert executor.heartbeat([COMMAND_ID]) == {}
    executor.publish_output(COMMAND_ID, OutputSnapshot(9, "late data"))
    assert not executor.finish(COMMAND_ID, ProcessProbeResult("exited", 0), OutputSnapshot())

    assert replacement.finish(COMMAND_ID, ProcessProbeResult("unknown", cleanup_pending=True), OutputSnapshot())
    async with sessions() as db:
        row = await db.get(SessionCommand, COMMAND_ID)
        assert (row.status, row.output, row.cleanup_pending) == ("unknown", "kept", True)
    assert sandbox.container_activity("original", thread_id=run.thread_id)[0]
    provider = CubeSandboxProvider(repository=sandbox)
    assert provider.status(run.uid)["active_operations"] == 1

    assert replacement.finish(COMMAND_ID, ProcessProbeResult("unknown"), OutputSnapshot())
    assert not sandbox.container_activity("original", thread_id=run.thread_id)[0]
    assert provider.status(run.uid)["active_operations"] == 0


async def test_project_delete_waits_for_command_cleanup_after_run_ends(sessions, runtime):
    """Run 和 Turn 已结束时，未结清的命令仍阻止软删除项目。"""
    run, _, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    assert executor.claim(find_candidate(executor, COMMAND_ID), {"backend": "container", "container_id": "original"})
    assert executor.finish(COMMAND_ID, ProcessProbeResult("unknown", cleanup_pending=True), OutputSnapshot())

    async with sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        current.status = "failed"
        current.finished_at = utc_now()
        turn = await db.get(AgentTurn, run.turn_id)
        turn.status = "failed"
        turn.finished_at = current.finished_at
        (await db.get(Project, "input-project")).selection_status = "selectable"

    async with sessions() as db:
        with pytest.raises(StateConflictError, match="项目内仍有执行或待处理输入"):
            await delete_project_view(uid=run.uid, project_id="input-project", db=db)
    async with sessions() as db:
        assert (await db.get(Project, "input-project")).status == "active"

    assert executor.finish(COMMAND_ID, ProcessProbeResult("unknown"), OutputSnapshot())
    async with sessions() as db:
        result = await delete_project_view(uid=run.uid, project_id="input-project", db=db)
        assert result["archived_threads"] == 1
    async with sessions() as db:
        assert (await db.get(Project, "input-project")).status == "deleted"


def find_candidate(executor, command_id):
    """从当前测试登记的少量候选中查找指定许可。"""
    return next((row for row in executor.pending_candidates(10, exclude=[]) if row.identity.command_id == command_id), None)


async def register(db, runtime, identity=COMMAND_ID):
    """通过正式登记入口创建许可。"""
    run, scope, _executor = runtime
    return await SessionCommandRepository(db).register(*scope, identity, run.id, "owner", "stream", 60)


async def wait_for_command(sessions, condition, *, command_id=COMMAND_ID):
    """从新事务回读满足条件的持久命令。"""
    status = "unread"
    try:
        async with asyncio.timeout(12):
            while True:
                async with sessions() as db:
                    row = await db.get(SessionCommand, command_id)
                    status = row.status
                    if condition(row):
                        return row
                await asyncio.sleep(0.1)
    except TimeoutError:
        pytest.fail(f"Command {command_id} did not reach the expected state; last status: {status}")


async def test_synchronous_execution_recovers_only_cleanup_and_never_stores_output(runtime, connect):
    """同步占用独立于对话。失联后只能接管原句柄，未确认清理前不能释放。"""
    run, _, executor = runtime
    sandbox = SandboxRepository()
    replacement = ExecutionRepository(connect)
    executor.register_request(COMMAND_ID, run.uid, 30)
    executor.register_request("abandoned", run.uid, 30)
    with connect() as conn:
        assert sandbox.active_operation_count(conn, run.uid) == 2
        conn.execute("UPDATE sandbox_executions SET observed_at=now()-interval '1 minute' WHERE id='abandoned'")
    assert executor.pending_candidates(10, exclude=[]) == []
    assert not executor.claim_request("abandoned", {})
    replacement.expire_starting(limit=10)
    assert executor.heartbeat([COMMAND_ID, "abandoned"]) == {COMMAND_ID: False}

    resource = {"backend": "cube", "generation": 1, "cube_id": "original", "ref": COMMAND_ID}
    assert executor.claim_request(COMMAND_ID, resource)
    assert not replacement.claim_request(COMMAND_ID, resource)
    executor.discard_request(COMMAND_ID)
    assert executor.finish(COMMAND_ID, ProcessProbeResult("unknown", cleanup_pending=True), OutputSnapshot(6, "secret"))
    with connect() as conn:
        assert sandbox.active_operation_count(conn, run.uid) == 1
        assert not conn.execute("SELECT 1 FROM session_commands").fetchone()
        assert "secret" not in conn.execute("SELECT row_to_json(e)::text FROM sandbox_executions e").fetchone()["row_to_json"]
        conn.execute("UPDATE sandbox_executions SET observed_at=now()-interval '1 minute'")
    [recovered] = replacement.recover(1)
    assert recovered["kind"] == "request" and recovered["thread_id"] is None and recovered["process_ref"] == resource
    assert not executor.finish(COMMAND_ID, ProcessProbeResult("cancelled"), OutputSnapshot())
    assert replacement.finish(COMMAND_ID, ProcessProbeResult("cancelled"), OutputSnapshot())
    with connect() as conn:
        assert sandbox.active_operation_count(conn, run.uid) == 0
        assert not conn.execute("SELECT 1 FROM sandbox_executions").fetchone()
