"""真实 PostgreSQL 验证启动许可、命令作用域和运行清理。"""

import asyncio
import os
import uuid
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psycopg
import pytest
from psycopg.rows import dict_row
from sqlalchemy import select, text

from test.integration.services.agent_input_fixtures import sessions as sessions
from test.integration.services.agent_input_fixtures import SCOPE, send_input, start_input_run
from test.integration.support.postgres_schema import scoped_manager
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_current_schema
from yuxi.migrations.schema import create_schema_version_table, record_schema_version
from yuxi.migrations.session_commands import downgrade_session_commands, upgrade_session_commands
from yuxi.modules.agents.models.definitions import AgentEnv
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun, AgentRunAttempt
from yuxi.modules.agents.models.sandbox import SessionCommand, UserSandbox
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sandbox import SandboxRepository
from yuxi.modules.agents.repositories.session_commands import (
    RunnerCommandRepository,
    SessionCommandRepository,
    has_session_commands,
)
from yuxi.modules.agents.runtime.sandbox import run_commands
from yuxi.modules.agents.runtime.sandbox.command_result import CommandReceipt, OutputSnapshot
from yuxi.modules.agents.runtime.sandbox.cube_provider import CubeSandboxProvider
from yuxi.modules.agents.runtime.sandbox.managed_process import CommandExecution
from yuxi.modules.agents.services import run_lifecycle, runner, turns
from yuxi.modules.agents.services.transport import wait_sandbox_event
from yuxi.modules.workspace.models import Project
from yuxi.sandbox_runner.commands import SandboxCommandRunner
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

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
    return run, (run.uid, run.app_id, run.thread_id), RunnerCommandRepository(connect)


async def test_container_activity_spans_preparation_and_uses_exact_container(sessions, runtime):
    """未接手许可保护准备中的环境，结束后只给原容器留下空闲时钟。"""
    run, _, executor = runtime
    assert executor.container_activity("original", thread_id=run.thread_id) == (False, None)
    async with sessions.begin() as db:
        assert await register(db, runtime)
    assert executor.container_activity("original", thread_id=run.thread_id) == (True, None)
    assert executor.container_activity("original") == (False, None)
    candidate = executor.candidate(COMMAND_ID)
    assert candidate["thread_id"] == run.thread_id
    assert executor.claim(candidate, {"backend": "container", "container_id": "original"})
    active, claimed_at = executor.container_activity("original", thread_id=run.thread_id)
    assert active and claimed_at is not None
    assert executor.container_activity("original") == (True, claimed_at)
    assert executor.container_activity("replacement", thread_id=run.thread_id) == (False, None)
    assert executor.finish(COMMAND_ID, CommandExecution("exited", 0), OutputSnapshot())
    active, finished_at = executor.container_activity("original", thread_id=run.thread_id)
    assert not active and finished_at >= claimed_at


async def test_runner_reads_current_environment_and_rechecks_workdir(sessions, runtime):
    """从用户配置读取环境，旧工作目录的候选不能领取。"""
    run, _scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    candidate = executor.candidate(COMMAND_ID)
    assert (candidate["workdir"], candidate["env"]) == (WORKDIR, {})

    async with sessions.begin() as db:
        db.add(AgentEnv(uid=run.uid, env={"AFTER": "new value"}))
        (await db.get(Project, "input-project")).workdir_path = "projects/renamed"
    assert not executor.claim(candidate, {})
    candidate = executor.candidate(COMMAND_ID)
    assert (candidate["workdir"], candidate["env"]) == ("projects/renamed", {"AFTER": "new value"})
    assert executor.claim(candidate, {})


async def test_finishing_cube_command_updates_idle_clock(sessions, runtime):
    """命令终态推进空闲起点，其他 VM 操作不能覆盖较新的时间。"""
    run, _, executor = runtime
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
    assert executor.claim(executor.candidate(COMMAND_ID), {"backend": "cube", "generation": 1, "cube_id": "original"})
    sandbox = SandboxRepository()
    with sandbox.user_lock(run.uid) as connection, connection.transaction():
        stale = sandbox.environment(connection, run.uid)
        sandbox.add_command(connection, {"id": "independent", "uid": run.uid, "generation": 1, "kind": "file", "deadline": utc_now()})
        assert executor.finish(COMMAND_ID, CommandExecution("exited", 0), OutputSnapshot())
        latest = sandbox.environment(connection, run.uid)["last_active_at"]
        sandbox.save_environment(connection, stale)
        assert sandbox.environment(connection, run.uid)["last_active_at"] == latest
        sandbox.remove_command(connection, run.uid, "independent")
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


async def test_expiring_permit_excludes_replay_waiting_on_run_lock(sessions, runtime):
    """旧任务在 Run 锁上等待时已过期，结算后不能领取或再补发。"""
    run, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
        assert await SessionCommandRepository(db).pending_dispatch_ids() == [COMMAND_ID]
    candidate = executor.candidate(COMMAND_ID)
    async with sessions.begin() as db:
        await db.scalar(select(AgentRun.id).where(AgentRun.id == run.id).with_for_update(key_share=True))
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
    async with sessions() as db:
        repo = SessionCommandRepository(db)
        assert await repo.pending_dispatch_ids() == []
        assert (await db.get(SessionCommand, COMMAND_ID)).claimed_at is None


async def test_runner_expires_only_unlocked_stale_permits(sessions, runtime):
    """巡检跳过持锁的 Run，解锁后批量结算过期许可，不影响新许可。"""
    run, _scope, executor = runtime
    stale = {"a" * 32, "c" * 32}
    async with sessions.begin() as db:
        for identity in stale:
            await register(db, runtime, identity)
            row = await db.get(SessionCommand, identity)
            row.started_at -= timedelta(seconds=31)
        await register(db, runtime)
    async with sessions.begin() as db:
        await db.scalar(select(AgentRun.id).where(AgentRun.id == run.id).with_for_update(key_share=True))
        assert executor.expire_starting(limit=10) == []
    assert set(executor.expire_starting(limit=10)) == stale
    async with sessions() as db:
        repo = SessionCommandRepository(db)
        assert await repo.pending_dispatch_ids() == [COMMAND_ID]
        for identity in stale:
            assert (await db.get(SessionCommand, identity)).status == "not_started"


async def test_claim_persists_output_and_independent_cursors(sessions, runtime, connect):
    """一次领取、两个读者分别读取 UTF-8 窗口，并保留自然退出码。"""
    run, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
        (await db.get(SessionCommand, COMMAND_ID)).started_at -= timedelta(seconds=25)
    candidate = executor.candidate(COMMAND_ID)
    assert executor.claim(candidate, {})
    assert not RunnerCommandRepository(connect).claim(candidate, {})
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

    assert executor.finish(COMMAND_ID, CommandExecution("exited", exit_code=124), OutputSnapshot(9, "中文尾end"))
    async with sessions() as db:
        repo = SessionCommandRepository(db)
        row = await db.get(SessionCommand, COMMAND_ID)
        assert (row.status, row.exit_code, row.output) == ("exited", 124, "中文尾end")
        with pytest.raises(ResourceNotFoundError, match="命令不可用"):
            await repo.stop(scope[0], "another-app", scope[2], COMMAND_ID, run_id=run.id, owner="owner")
        await db.refresh(row)
        assert row.cancel_requested_at is None


async def test_waiting_cancel_closes_own_run_and_waits_for_confirmed_stop(sessions, runtime):
    """暂停保留已接手命令。后来取消同一等待点时，必须等 Runner 核实停止。"""
    run, _scope, executor = runtime
    pending = "c" * 32
    async with sessions.begin() as db:
        assert await register(db, runtime)
        assert await register(db, runtime, pending)
    assert executor.claim(executor.candidate(COMMAND_ID), {})

    async with sessions.begin() as db:
        _, changed = await AgentRunRepository(db).set_terminal_status(run.id, status="interrupted", worker_id="owner")
        assert changed
    async with sessions() as db:
        attempt = await db.scalar(select(AgentRunAttempt).where(AgentRunAttempt.run_id == run.id))
        assert attempt.finished_at is not None
        assert (await db.get(SessionCommand, pending)).status == "not_started"
        assert (await db.get(SessionCommand, COMMAND_ID)).cancel_requested_at is None
        assert await db.scalar(select(has_session_commands([run.thread_id], run.uid)))

    async with sessions.begin() as db:
        paused = await AgentRunRepository(db).request_waiting_run_stop(run_id=run.id, uid=run.uid)
        assert paused.status == "interrupted"
    assert executor.heartbeat([COMMAND_ID]) == {COMMAND_ID: True}
    assert not await run_lifecycle.complete_run_runtime_cleanup(paused)
    assert executor.finish(COMMAND_ID, CommandExecution("cancelled"), OutputSnapshot())
    assert await run_lifecycle.complete_run_runtime_cleanup(paused)


async def test_cancel_waits_for_target_run_and_keeps_prior_background_command(sessions, runtime):
    """正常完成保留后台命令，取消下一轮时仅等待目标 Run 的停止确认。"""
    original, scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    assert executor.claim(executor.candidate(COMMAND_ID), {})

    accepted = await send_input(sessions, "next run", mode="follow_up")
    async with sessions.begin() as db:
        previous = await db.get(AgentRun, original.id)
        output = Message(
            session_record_id=original.session_record_id, role="assistant", content="finished", run_id=original.id, turn_id=original.turn_id
        )
        db.add(output)
        await db.flush()
        previous.output_message_id = output.id
        await run_lifecycle.settle_run(db=db, run=previous, worker_id="owner", status="completed", token_usage=None)
    assert await run_lifecycle.complete_run_runtime_cleanup(previous)
    async with sessions() as db:
        previous = await db.get(AgentRun, original.id)
    await run_lifecycle.finish_run_lifecycle(previous)
    async with sessions() as db:
        target_id = (await db.get(AgentInput, accepted["input_id"])).consumed_run_id
    assert target_id is not None and target_id != original.id
    target_command = "c" * 32
    async with sessions.begin() as db:
        target, acquired = await AgentRunRepository(db).mark_running(target_id, worker_id="owner", lease_seconds=60)
        assert acquired
        assert await register(db, (target, scope, executor), target_command)
    assert executor.claim(executor.candidate(target_command), {})

    async with sessions() as db:
        await turns.cancel_turn(db=db, scope=SCOPE, thread_id=target.thread_id, turn_id=target.turn_id, idempotency_key="cancel-target")
    async with sessions.begin() as db:
        target = await db.get(AgentRun, target_id)
        await run_lifecycle.settle_run(db=db, run=target, worker_id="owner", status="cancelled", token_usage=None)
    assert not await run_lifecycle.complete_run_runtime_cleanup(target)
    async with sessions() as db:
        assert (await db.get(AgentTurn, target.turn_id)).status == "cancelling"
        assert (await db.get(AgentRun, target_id)).runtime_cleanup_pending
        prior = await db.get(SessionCommand, COMMAND_ID)
        assert prior.status == "running" and prior.cancel_requested_at is None
        assert (await db.get(SessionCommand, target_command)).cancel_requested_at is not None

    assert executor.finish(target_command, CommandExecution("cancelled"), OutputSnapshot())
    assert await run_lifecycle.complete_run_runtime_cleanup(target)
    async with sessions() as db:
        assert (await db.get(AgentTurn, target.turn_id)).status == "cancelled"
        assert not (await db.get(AgentRun, target_id)).runtime_cleanup_pending
        assert (await db.get(SessionCommand, COMMAND_ID)).status == "running"


async def test_wait_reads_unclaimed_permit_closed_by_run(sessions, runtime, monkeypatch):
    """等待中的未接手命令能读到 Run 事务撤销的许可。"""
    run, _, _ = runtime
    command_id = uuid.uuid4().hex
    async with sessions.begin() as db:
        assert await register(db, runtime, command_id)

    waiting = asyncio.Event()

    async def observe_wait(command_id, cursor, timeout):
        """在工具已看到 starting 后让独立事务结算 Run。"""
        waiting.set()
        return await wait_sandbox_event(command_id, cursor, timeout)

    monkeypatch.setattr(run_commands, "wait_sandbox_event", observe_wait)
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
        receipt = await asyncio.wait_for(result, 5)
    assert receipt.status == "not_started"


@pytest.mark.parametrize("command_status", ["starting", "running", "exited"])
async def test_worker_retries_only_before_any_command_claim(sessions, connect, monkeypatch, command_status):
    """可重试异常只交还未领取过命令的 Run，已退出的命令也算领取过。"""
    run = await start_input_run(sessions, running=False)
    executor = RunnerCommandRepository(connect)
    scope = (run.uid, run.app_id, run.thread_id)
    snapshot = OutputSnapshot(4, "once")

    async def stream_with_transient_failure(**kwargs):
        """在真实登记和领取之后，从模型流注入临时连接错误。"""
        async with sessions.begin() as db:
            assert await SessionCommandRepository(db).register(*scope, COMMAND_ID, run.id, kwargs["meta"]["worker_id"], "echo once", 60)
        if command_status != "starting":
            assert executor.claim(executor.candidate(COMMAND_ID), {})
            executor.publish_output(COMMAND_ID, snapshot)
        if command_status == "exited":
            assert executor.finish(COMMAND_ID, CommandExecution("exited", 0), snapshot)
        raise ConnectionError("transient connection failure")
        yield

    prepared = SimpleNamespace(
        context=SimpleNamespace(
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

    if command_status == "starting":
        with pytest.raises(runner.RetryableRunError, match="transient connection failure"):
            await runner.process_agent_run({"job_try": 1}, run.id)
    elif command_status == "running":
        with pytest.raises(runner.RuntimeCleanupPendingError):
            await runner.process_agent_run({"job_try": 1}, run.id)
        assert executor.heartbeat([COMMAND_ID]) == {COMMAND_ID: True}
        assert executor.finish(COMMAND_ID, CommandExecution("cancelled"), OutputSnapshot())
    else:
        await runner.process_agent_run({"job_try": 1}, run.id)
    if command_status != "starting":
        await runner.process_agent_run({"job_try": 2}, run.id)

    async with sessions() as db:
        current = await db.get(AgentRun, run.id)
        command = await db.get(SessionCommand, COMMAND_ID)
        (attempt,) = (await db.scalars(select(AgentRunAttempt).where(AgentRunAttempt.run_id == run.id))).all()
        assert not current.runtime_cleanup_pending
        if command_status == "starting":
            assert (current.status, attempt.outcome) == ("pending", "retry_released")
            assert (command.status, command.claimed_at) == ("cancelled", None)
        else:
            assert (current.status, attempt.outcome) == ("failed", "failed")
            assert (await db.get(AgentTurn, run.turn_id)).status == "failed"
            assert "可在本对话中查询命令结果" in current.error_message
            assert (command.output, command.output_position, command.cleanup_pending) == ("once", 4, False)
            if command_status == "running":
                assert command.status == "cancelled" and command.cancel_requested_at is not None
            else:
                assert (command.status, command.exit_code, command.cancel_requested_at) == ("exited", 0, None)


async def test_previously_requeued_run_with_claimed_command_fails_before_execution(sessions, runtime, monkeypatch):
    """消费旧版本已交还的任务时，仍禁止重新提交原输入。"""
    run, _scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    assert executor.claim(executor.candidate(COMMAND_ID), {})
    assert executor.finish(COMMAND_ID, CommandExecution("exited", 0), OutputSnapshot(4, "once"))

    async with sessions.begin() as db:
        current = await db.get(AgentRun, run.id)
        current.status = "pending"
        current.worker_id = current.lease_expires_at = current.heartbeat_at = None
        attempt = await db.scalar(select(AgentRunAttempt).where(AgentRunAttempt.run_id == run.id))
        attempt.finished_at, attempt.outcome = utc_now(), "retry_released"

    preparation = AsyncMock(side_effect=AssertionError("已领取命令的 Run 不应重新准备执行"))
    monkeypatch.setattr(runner, "prepare_and_record_run_execution", preparation)
    await runner.process_agent_run({"job_try": 2}, run.id)
    async with sessions() as db:
        assert (await db.get(AgentTurn, run.turn_id)).status == "failed"
        current = await db.get(AgentRun, run.id)
        assert current.status == "failed" and "可在本对话中查询命令结果" in current.error_message
        assert (await db.get(SessionCommand, COMMAND_ID)).output == "once"


async def test_migration_preserves_legacy_output_and_never_reissues_legacy_permits(sessions, runtime):
    """从真实 10 升级，保留历史窗口且关闭旧许可，确认新版活动时拒绝回退。"""
    run, scope, executor = runtime
    manager = scoped_manager(sessions.kw["bind"])
    await create_schema_version_table(manager)
    await record_schema_version(manager, "business", 12)
    await record_schema_version(manager, "knowledge", 2)
    await downgrade_session_commands(manager)
    async with manager.async_engine.begin() as conn:
        # 还原 10 的业务列，detached 只有旧 ORM 提供的默认值。
        await conn.execute(
            text(
                "ALTER TABLE session_commands DROP COLUMN claimed_at, DROP COLUMN executor_id, "
                "DROP COLUMN cancel_requested_at, DROP COLUMN process_ref, DROP COLUMN cleanup_pending, DROP COLUMN output_incomplete, "
                "ALTER COLUMN detached DROP DEFAULT"
            )
        )
        for identity, status, output, position in (
            (COMMAND_ID, "running", "尾段", 300),
            ("c" * 32, "starting", "", 0),
        ):
            await conn.execute(
                text(
                    "INSERT INTO session_commands (id,run_id,uid,thread_id,owner,command,started_at,observed_at,timeout_seconds,"
                    "status,output,output_position,truncated,detached,read_position,last_receipt) "
                    "VALUES (:id,:run_id,:uid,:thread_id,'owner','demo',now(),now(),30,:status,:output,:position,false,true,2,'{}')"
                ),
                {
                    "id": identity,
                    "run_id": run.id,
                    "uid": run.uid,
                    "thread_id": run.thread_id,
                    "status": status,
                    "output": output,
                    "position": position,
                },
            )
    assert (await get_schema_versions(manager))["business"] == 10
    await upgrade_session_commands(manager)
    await upgrade_session_commands(manager)
    await require_current_schema(manager)

    async with sessions.begin() as db:
        repo = SessionCommandRepository(db)
        legacy = CommandReceipt.read(await db.get(SessionCommand, COMMAND_ID), 0)
        assert (legacy.status, legacy.output, legacy.next_cursor, legacy.truncated) == ("unknown", "尾段", 300, True)
        assert legacy.output_incomplete
        assert (await db.get(SessionCommand, "c" * 32)).status == "not_started"
        assert await repo.pending_dispatch_ids() == []
        assert await register(db, runtime, "d" * 32)
    assert executor.candidate(COMMAND_ID) is None
    with pytest.raises(RuntimeError, match="排空沙盒命令"):
        await downgrade_session_commands(manager)
    await require_current_schema(manager)

    async with sessions.begin() as db:
        await SessionCommandRepository(db).stop(*scope, "d" * 32, run_id=run.id, owner="owner")
    await downgrade_session_commands(manager)
    await downgrade_session_commands(manager)
    assert (await get_schema_versions(manager))["business"] == 10
    async with manager.async_engine.connect() as conn:
        result = await conn.execute(
            text("SELECT status, output, output_position, detached, read_position, last_receipt FROM session_commands WHERE id=:id"),
            {"id": COMMAND_ID},
        )
        assert result.one() == ("unknown", "尾段", 300, True, 2, {})

    await upgrade_session_commands(manager)
    async with sessions() as db:
        assert (await db.get(SessionCommand, COMMAND_ID)).output_incomplete


async def test_upgrade_early_business_eleven_requires_drain_and_preserves_results(sessions, runtime):
    """缺列的早期 11 需要离线迁移，排空后保留退出证据并撤销旧启动许可。"""
    _run, _scope, executor = runtime
    pending = "c" * 32
    async with sessions.begin() as db:
        assert await register(db, runtime)
        assert await register(db, runtime, pending)
    assert executor.claim(executor.candidate(COMMAND_ID), {})
    executor.publish_output(COMMAND_ID, OutputSnapshot(9, "saved"))

    manager = scoped_manager(sessions.kw["bind"])
    await create_schema_version_table(manager)
    await record_schema_version(manager, "business", 11)
    await record_schema_version(manager, "knowledge", 2)
    async with manager.async_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE session_commands DROP COLUMN output_incomplete"))
        await conn.execute(text("ALTER TABLE agent_run_attempts ADD COLUMN command_workdir text, ADD COLUMN command_env_ciphertext text"))
        await conn.execute(text("UPDATE agent_run_attempts SET command_env_ciphertext='legacy-snapshot'"))

    with pytest.raises(RuntimeError, match="business=11"):
        await require_current_schema(manager)
    with pytest.raises(RuntimeError, match="排空沙盒命令"):
        await upgrade_session_commands(manager)
    assert (await get_schema_versions(manager))["business"] == 11
    async with manager.async_engine.begin() as conn:
        assert await conn.scalar(text("SELECT command_env_ciphertext FROM agent_run_attempts")) == "legacy-snapshot"
        await conn.execute(
            text("UPDATE session_commands SET status='exited', exit_code=7, cleanup_pending=false WHERE id=:id"),
            {"id": COMMAND_ID},
        )

    await upgrade_session_commands(manager)
    await upgrade_session_commands(manager)
    await require_current_schema(manager)
    assert (await get_schema_versions(manager))["business"] == 12
    async with sessions() as db:
        saved = CommandReceipt.read(await db.get(SessionCommand, COMMAND_ID), 0)
        assert (saved.status, saved.exit_code, saved.output, saved.next_cursor) == ("exited", 7, "saved", 9)
        assert (await db.get(SessionCommand, pending)).status == "not_started"
    assert executor.candidate(pending) is None
    async with manager.async_engine.connect() as conn:
        columns = (await conn.execute(text("SELECT * FROM agent_run_attempts LIMIT 0"))).keys()
        assert {"command_workdir", "command_env_ciphertext"}.isdisjoint(columns)


@pytest.mark.parametrize("isolation_fails", [False, True], ids=["isolated", "cleanup-pending"])
async def test_stop_settles_while_output_stream_is_blocked(sessions, runtime, isolation_fails):
    """输出流不返回时独立升级停止，保留现有输出并阻止迟到流改写。"""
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
            return CommandExecution("exited", 3)
        return CommandExecution("running")

    def isolate(identity, resource):
        """记录被隔离的原命令资源，注入隔离失败。"""
        isolated.append((identity.command_id, resource))
        if isolation_fails:
            raise OSError("isolation unavailable")
        return CommandExecution("unknown")

    backend = SimpleNamespace(
        prepare_managed=lambda _request, ref: {"backend": "container", "container_id": "original", "exec_id": "exec", "ref": ref},
        execute_managed=execute,
        probe_managed=probe,
        isolate_managed=isolate,
        release_managed=Mock(),
    )
    runner = SandboxCommandRunner(backend, executor, max_jobs=1, notify=AsyncMock())
    processing = asyncio.create_task(runner.process(COMMAND_ID))
    try:
        running = await maintain_until(runner, sessions, lambda row: row.output == "kept")
        assert running.status == "running" and running.claimed_at is not None
        async with sessions.begin() as db:
            row = await SessionCommandRepository(db).stop(*scope, COMMAND_ID, run_id=run.id, owner="owner")
            assert row.cancel_requested_at is not None

        stopped = await maintain_until(runner, sessions, lambda row: row.status != "running")
        assert not stream_finished.is_set()
        assert stop_probed.is_set()
        assert isolated == [(COMMAND_ID, running.process_ref)]
        assert (stopped.status, stopped.exit_code, stopped.cleanup_pending) == ("unknown", None, isolation_fails)
        receipt = CommandReceipt.read(stopped, 0)
        assert receipt.cancel_requested and receipt.output_incomplete and not receipt.truncated
        assert (receipt.output, receipt.next_cursor) == ("kept", 4)

        release_stream.set()
        assert await asyncio.to_thread(stream_finished.wait, 5)
        await asyncio.wait_for(processing, timeout=5)
        async with sessions() as db:
            row = await db.get(SessionCommand, COMMAND_ID)
            assert CommandReceipt.read(row, 0) == receipt
            assert row.cleanup_pending is isolation_fails
    finally:
        release_stream.set()
        try:
            await asyncio.wait_for(processing, timeout=5)
        finally:
            await runner.close()


async def test_runner_recovery_marks_output_incomplete_with_trusted_exit(sessions, runtime, connect):
    """失联接管保留已发布窗口和真实退出码，并让旧执行器失去写权。"""
    _run, _scope, executor = runtime
    async with sessions.begin() as db:
        assert await register(db, runtime)
    reference = {"backend": "container", "container_id": "original", "exec_id": "exec", "ref": COMMAND_ID}
    assert executor.claim(executor.candidate(COMMAND_ID), reference)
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
        return CommandExecution("exited", 7)

    backend = SimpleNamespace(probe_managed=probe, release_managed=Mock())
    runner = SandboxCommandRunner(backend, RunnerCommandRepository(connect), max_jobs=1, notify=AsyncMock())
    try:
        await runner.maintain()
        assert await asyncio.to_thread(probe_started.wait, 5)
        executor.publish_output(COMMAND_ID, OutputSnapshot(14, "late data"))
        assert not executor.finish(COMMAND_ID, CommandExecution("exited", 0), OutputSnapshot())

        release_probe.set()
        row = await maintain_until(runner, sessions, lambda row: row.status != "running")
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
    assert executor.claim(executor.candidate(COMMAND_ID), reference)
    executor.publish_output(COMMAND_ID, OutputSnapshot(4, "kept"))
    async with sessions.begin() as db:
        row = await db.get(SessionCommand, COMMAND_ID)
        row.observed_at -= timedelta(seconds=31)

    sandbox = SandboxRepository()
    replacement = RunnerCommandRepository(connect)
    [recovered] = replacement.recover(1)
    assert recovered["process_ref"] == reference
    assert executor.candidate(COMMAND_ID) is None
    assert executor.heartbeat([COMMAND_ID]) == {}
    executor.publish_output(COMMAND_ID, OutputSnapshot(9, "late data"))
    assert not executor.finish(COMMAND_ID, CommandExecution("exited", 0), OutputSnapshot())

    assert replacement.finish(COMMAND_ID, CommandExecution("unknown", cleanup_pending=True), OutputSnapshot())
    async with sessions() as db:
        row = await db.get(SessionCommand, COMMAND_ID)
        assert (row.status, row.output, row.cleanup_pending) == ("unknown", "kept", True)
    assert replacement.container_activity("original", thread_id=run.thread_id)[0]
    provider = CubeSandboxProvider(repository=sandbox)
    assert provider.status(run.uid)["active_operations"] == 1

    assert replacement.finish(COMMAND_ID, CommandExecution("unknown"), OutputSnapshot())
    assert not replacement.container_activity("original", thread_id=run.thread_id)[0]
    assert provider.status(run.uid)["active_operations"] == 0


async def register(db, runtime, identity=COMMAND_ID):
    """通过正式登记入口创建许可。"""
    run, scope, _executor = runtime
    return await SessionCommandRepository(db).register(*scope, identity, run.id, "owner", "stream", 60)


async def maintain_until(runner, sessions, condition):
    """运行独立维护循环，并从新事务回读满足条件的命令。"""
    status = "unread"
    try:
        async with asyncio.timeout(12):
            while True:
                await runner.maintain()
                async with sessions() as db:
                    row = await db.get(SessionCommand, COMMAND_ID)
                    status = row.status
                    if condition(row):
                        return row
                await asyncio.sleep(0.1)
    except TimeoutError:
        pytest.fail(f"Command {COMMAND_ID} did not reach the expected state; last status: {status}")
