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


async def test_queued_launch_can_be_claimed_once_after_turn_end(sessions, monkeypatch):
    """原轮结束后只接受同一条排队指令一次，冷启动完成时也可复核原归属。"""
    from sqlalchemy import text

    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.repositories.sandbox import SandboxRepository
    from yuxi.shared.errors import StateConflictError

    run = await start_input_run(sessions)
    command_id = "b" * 32
    now = utc_now()
    async with sessions.begin() as db:
        old = await db.get(AgentRun, run.id)
        old.status = "completed"
        old.worker_id = old.lease_expires_at = None
        db.add(
            SessionCommand(
                id=command_id,
                uid=run.uid,
                thread_id=run.thread_id,
                run_id=run.id,
                owner="owner",
                command="exit 7",
                timeout_seconds=60,
                started_at=now,
                observed_at=now,
                detached=True,
                status="starting",
                output="",
                truncated=False,
            )
        )
        schema = await db.scalar(text("select current_schema()"))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    executor = SandboxRepository()

    def claim(owner="owner", command="exit 7", timeout=60):
        """从同步 executor 打开独立数据库连接。"""
        return executor.claim_model_launch(run.uid, run.id, owner, command_id, command, timeout)

    for args in (("other", "exit 7", 60), ("owner", "exit 0", 60), ("owner", "exit 7", 99)):
        with pytest.raises(StateConflictError):
            claim(*args)
    assert not claim()
    with pytest.raises(StateConflictError):
        claim()
    with executor.connect() as connection:
        executor.require_run_owner(connection, run.uid, run.id, "owner", model_command_id=command_id)
        for owner, identity in (("other", command_id), ("owner", None), ("owner", "c" * 32)):
            with pytest.raises(StateConflictError):
                executor.require_run_owner(connection, run.uid, run.id, owner, model_command_id=identity)
    async with sessions() as oracle:
        assert (await oracle.get(SessionCommand, command_id)).launch_claimed
