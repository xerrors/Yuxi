"""用独立 PostgreSQL schema 验证定时工具身份、重放和目标范围。"""

import asyncio
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest
from langchain_core.tools import ToolException
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.extensions.plugins.schedules import tools as schedules
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.schedules.service import build_stable_id, create_scheduled_job, run_scheduled_job_now, update_scheduled_job
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_schedule_tools_enforce_caller_scope_and_replay(monkeypatch, enabled_assistant, tmp_path):
    """相同创建调用可重放，失效身份、越界任务及审批提权都不能改写事实。"""
    schema, admin, engine, manager = await create_isolated_manager("schedule_tools")
    manager.AsyncSession = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(schedules, "pg_manager", manager)
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    context = SimpleNamespace(uid="owner", thread_id="thread", run_id="run", worker_id="worker")
    runtime = ToolRuntime(state={}, context=context, config={}, stream_writer=lambda _: None, tool_call_id="create", store=None)
    create = schedules.upsert_scheduled_task.coroutine
    pause = schedules.pause_scheduled_task.coroutine
    delete = schedules.delete_scheduled_task.coroutine
    listing = schedules.list_scheduled_tasks.coroutine
    fields = dict(name="检查", prompt="核对库存", cron_expression="0 9 * * *", timezone="UTC")
    try:
        await create_business_tables(manager)
        async with manager.get_async_session_context() as db:
            dept = Department(name="测试部门")
            db.add(dept)
            await db.flush()
            db.add(User(uid="owner", username="owner", password_hash="unused", department_id=dept.id))
            await db.flush()
            db.add(Agent(slug="agent", backend_id="ChatbotAgent", name="测试", created_by="owner", visibility="private", share_config={}))
            for project in ("current", "other"):
                db.add(
                    Project(
                        id=project, uid="owner", name=project, workdir_path=project, directory_mode="managed", selection_status="selectable"
                    )
                )
            await db.flush()
            thread = Session(thread_id="thread", uid="owner", agent_id="agent", project_id="current")
            db.add(thread)
            await db.flush()
            turn = await AgentTurnRepository(db).create(turn_id="turn", thread_id="thread", uid="owner", app_id=None)
            run = await AgentRunRepository(db).create_run(
                run_id="run",
                thread_id="thread",
                agent_slug="agent",
                uid="owner",
                turn_id=turn.id,
                input_payload={},
                session_record_id=thread.id,
                source="chat",
                channel="web",
            )
            run.status, run.worker_id, run.lease_expires_at = "running", "worker", utc_now() + timedelta(minutes=5)
            await AgentTurnRepository(db).set_current(turn, run_id=run.id)

        for unknown in (
            {"jobId": "existing"},
            {"enabled": False},
            {"tool_approval_mode": "always_trust"},
            {"target_thread_id": "another-thread"},
        ):
            with pytest.raises(ValidationError, match="extra_forbidden"):
                await schedules.upsert_scheduled_task.ainvoke({**fields, **unknown})
        with pytest.raises(ToolException, match="恢复已有任务需要 job_id"):
            await create(runtime, resume=True, **fields)
        with pytest.raises(ToolException, match="prompt"):
            await create(runtime, name="不完整")
        with pytest.raises(ToolException, match="调用 ID"):
            await create(SimpleNamespace(context=context, tool_call_id=None), **fields)
        result = await create(runtime, **fields)
        job_id = result["job_id"]
        assert (await create(runtime, **fields))["job_id"] == job_id
        with pytest.raises(ToolException, match="其他定时任务创建意图"):
            await create(runtime, **{**fields, "prompt": "不同意图"})
        with pytest.raises(ToolException, match="要更新的字段"):
            await create(runtime, job_id=job_id)

        sibling_runtime = SimpleNamespace(context=context, tool_call_id="another")
        sibling = await create(sibling_runtime, **fields)
        page = await listing(runtime, limit=1)
        assert page == {"tasks": [sibling], "next_offset": 1}
        assert await listing(runtime, limit=1, offset=page["next_offset"]) == {"tasks": [result], "next_offset": None}
        assert (await listing(runtime, job_id))["tasks"] == [{**result, "prompt": fields["prompt"]}]

        invoke_update = schedules.upsert_scheduled_task.ainvoke
        update_args = {"runtime": runtime, "job_id": job_id}
        workspace = user_workspace_dir("owner")
        workspace.mkdir(parents=True)
        (workspace / "check.sh").write_text("# test\n")
        deadline = (utc_now() + timedelta(days=2)).replace(microsecond=0)
        for field, value, stored_value in (
            ("max_trigger_count", 3, 3),
            ("ends_at", deadline.isoformat(), deadline),
            ("check_script_path", "check.sh", "check.sh"),
        ):
            await invoke_update({**update_args, field: value})
            await invoke_update({**update_args, "name": fields["name"]})
            async with manager.AsyncSession() as db:
                assert getattr(await db.get(ScheduledAgentJob, job_id), field) == stored_value
            cleared = await invoke_update({**update_args, field: None})
            assert cleared[field] is None
            async with manager.AsyncSession() as db:
                assert getattr(await db.get(ScheduledAgentJob, job_id), field) is None

        await _assert_personal_key_scope(manager, runtime, job_id)
        await _assert_single_run_uses_trusted_session(manager, context)
        await _assert_lease_expires_while_waiting(manager, job_id, runtime)
        await _assert_competing_manual_request(manager, sibling["job_id"], job_id)
        await delete(sibling["job_id"], runtime)
        assert (await listing(runtime))["tasks"] == [result]

        async with manager.get_async_session_context() as db:
            user = await db.scalar(select(User).where(User.uid == "owner"))
            job = await db.get(ScheduledAgentJob, job_id)
            assert job.reuse_thread_id is None
            for changes in ({"target": "new_once"}, {"prompt": fields["prompt"]}, {"project_id": "other"}, {"target": "new"}):
                previous = job.reuse_thread_id
                await update_scheduled_job(db=db, user=user, job_id=job_id, data=changes)
                await db.refresh(job)
                if "prompt" in changes:
                    assert job.reuse_thread_id == previous
                elif changes.get("target") == "new":
                    assert job.reuse_thread_id is None
                else:
                    assert job.reuse_thread_id and job.reuse_thread_id != previous
            await update_scheduled_job(db=db, user=user, job_id=job_id, data={"project_id": "current"})
        async with manager.get_async_session_context() as db:
            assert await db.scalar(select(func.count()).select_from(ScheduledAgentJob).where(ScheduledAgentJob.deleted_at.is_(None))) == 1
            job = await db.get(ScheduledAgentJob, job_id)
            for index, (project, agent) in enumerate([("current", "agent"), ("other", "agent"), ("current", "different")]):
                db.add(
                    ScheduledAgentRun(
                        id=f"occ-{index}",
                        job_id=job_id,
                        thread_id=f"thread-{index}",
                        trigger="scheduled",
                        occurrence_key=str(index),
                        scheduled_for=utc_now(),
                        project_id=project,
                        agent_slug=agent,
                        session_title=job.name,
                        prompt="private",
                        tool_approval_mode="default",
                        status="skipped",
                        error_message="private",
                    )
                )
        recent = schedules.list_recent_scheduled_runs.coroutine
        [summary] = (await recent(runtime, job_id))["runs"]
        assert summary["occurrence_id"] == "occ-0" and summary["status"] == "skipped"
        assert summary["message_id"] is None and summary["thread_id"] is None
        assert not {"prompt", "error_message", "content", "messages"}.intersection(summary)
        async with manager.get_async_session_context() as db:
            job = await db.get(ScheduledAgentJob, job_id)
            job.project_id = "other"
        assert (await recent(runtime))["runs"] == []
        assert (await listing(runtime))["tasks"] == []
        with pytest.raises(ToolException, match="找不到"):
            await listing(runtime, job_id)
        with pytest.raises(ToolException, match="移出"):
            await create(runtime, **fields)
        with pytest.raises(ToolException, match="找不到"):
            await delete(job_id, runtime)
        async with manager.get_async_session_context() as db:
            job = await db.get(ScheduledAgentJob, job_id)
            assert job.deleted_at is None
            job.project_id, job.agent_slug = "current", "another-agent"
        assert (await listing(runtime))["tasks"] == []
        with pytest.raises(ToolException, match="找不到"):
            await pause(job_id, runtime)
        async with manager.get_async_session_context() as db:
            job = await db.get(ScheduledAgentJob, job_id)
            assert job.enabled
            job.agent_slug, job.tool_approval_mode = "agent", "always_trust"
        with pytest.raises(ToolException, match="始终信任"):
            await create(runtime, job_id=job_id, prompt="替换指令")

        for column, invalid in (("worker_id", "stale"), ("app_id", "app"), ("api_key_id", 1), ("lease_expires_at", utc_now())):
            async with manager.get_async_session_context() as db:
                run = await db.get(AgentRun, "run")
                previous = getattr(run, column)
                setattr(run, column, invalid)
            with pytest.raises(ToolException, match="有效运行会话"):
                await pause(job_id, runtime)
            async with manager.get_async_session_context() as db:
                assert (await db.get(ScheduledAgentJob, job_id)).enabled
                setattr(await db.get(AgentRun, "run"), column, previous)
        async with manager.get_async_session_context() as db:
            job = await db.get(ScheduledAgentJob, job_id)
            assert job.prompt == fields["prompt"]
            job.cron_expression = "broken"
        await pause(job_id, runtime)
        async with manager.get_async_session_context() as db:
            job = await db.get(ScheduledAgentJob, job_id)
            assert not job.enabled and job.cron_expression == "broken"
        await delete(job_id, runtime)
        with pytest.raises(ToolException, match="已删除"):
            await create(runtime, **fields)
        async with manager.get_async_session_context() as db:
            assert (await db.get(ScheduledAgentJob, job_id)).deleted_at is not None

        async with manager.AsyncSession() as deleting, manager.AsyncSession() as creating:
            stale = await creating.scalar(select(User).where(User.uid == "owner"))
            creator_pid = await creating.scalar(text("SELECT pg_backend_pid()"))
            owner = await deleting.scalar(select(User).where(User.uid == stale.uid).with_for_update())
            owner.is_deleted = 1
            await deleting.flush()
            request = {**fields, "agent_slug": "agent", "project_id": "current", "request_id": "concurrent-create"}
            task = asyncio.create_task(create_scheduled_job(user=stale, db=creating, data=request))
            try:
                async with asyncio.timeout(5):
                    while not await deleting.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": creator_pid}):
                        if task.done():
                            await task
                            pytest.fail("创建绕过了账号删除事务")
                        await asyncio.sleep(0.01)
                await deleting.commit()
                with pytest.raises(ResourceNotFoundError, match="用户不存在"):
                    await task
            finally:
                await deleting.rollback()
                await asyncio.gather(task, return_exceptions=True)
        async with manager.AsyncSession() as db:
            assert await db.scalar(select(ScheduledAgentJob.id).where(ScheduledAgentJob.creation_request_id == "concurrent-create")) is None
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def _assert_personal_key_scope(manager, runtime, job_id):
    """本人 Key 只能在登记的助理主会话执行调度工具，并在写入时复核有效性。"""
    async with manager.get_async_session_context() as db:
        user = await db.scalar(select(User).where(User.uid == "owner"))
        key = APIKey(
            name="手机", key_hash="fixture-key-hash", key_prefix="fixture", user_id=user.id, created_by=user.uid, access_level="agents"
        )
        other_user = User(uid="other", username="other", password_hash="unused", department_id=user.department_id)
        db.add_all([key, other_user])
        await db.flush()
        key_id, other_user_id = key.id, other_user.id
        (await db.get(AgentRun, "run")).api_key_id = key_id
        agent = await db.scalar(select(Agent).where(Agent.slug == "agent"))
        agent.backend_id = "Assistant"
        db.add(Session(thread_id="assistant-main", uid=user.uid, agent_id=agent.slug, project_id="current"))
        await db.flush()
        db.add(Assistant(uid=user.uid, agent_id=agent.id, project_id="current", main_thread_id="assistant-main"))
    pause = schedules.pause_scheduled_task.coroutine
    with pytest.raises(ToolException, match="有效运行会话"):
        await pause(job_id, runtime)

    async with manager.get_async_session_context() as db:
        (await db.get(Assistant, "owner")).main_thread_id = "thread"
    assert (await schedules.list_scheduled_tasks.coroutine(runtime, job_id))["tasks"][0]["job_id"] == job_id
    reminder_runtime = SimpleNamespace(context=runtime.context, tool_call_id="assistant-reminder")
    fields = {"name": "提醒", "prompt": "提醒我查看周报", "cron_expression": "0 9 * * *", "timezone": "UTC"}
    create = schedules.upsert_scheduled_task.coroutine
    reminder = await create(reminder_runtime, **fields)
    assert reminder["target"] == "this_session"
    assert (await create(reminder_runtime, **fields))["job_id"] == reminder["job_id"]
    async with manager.get_async_session_context() as db:
        assert (await db.get(ScheduledAgentJob, reminder["job_id"])).reuse_thread_id == runtime.context.thread_id
    await schedules.delete_scheduled_task.coroutine(reminder["job_id"], reminder_runtime)
    separate = SimpleNamespace(context=runtime.context, tool_call_id="separate")
    created = await create(separate, **fields, target="new")
    with pytest.raises(ToolException, match="其他定时任务创建意图"):
        await create(separate, **fields)
    await schedules.delete_scheduled_task.coroutine(created["job_id"], separate)

    for field, value in (
        ("user_id", other_user_id),
        ("app_id", "app"),
        ("access_level", "knowledge"),
        ("is_enabled", False),
        ("expires_at", utc_now()),
        ("revoked_at", utc_now()),
    ):
        async with manager.get_async_session_context() as db:
            key = await db.get(APIKey, key_id)
            previous = getattr(key, field)
            setattr(key, field, value)
        with pytest.raises(ToolException, match="有效运行会话"):
            await pause(job_id, runtime)
        async with manager.get_async_session_context() as db:
            assert (await db.get(ScheduledAgentJob, job_id)).enabled
            setattr(await db.get(APIKey, key_id), field, previous)

    async with manager.get_async_session_context() as db:
        (await db.get(AgentRun, "run")).api_key_id = None
        await db.delete(await db.get(Assistant, "owner"))
        agent = await db.scalar(select(Agent).where(Agent.slug == "agent"))
        agent.backend_id = "ChatbotAgent"


async def _assert_single_run_uses_trusted_session(manager, context):
    """工具回执投影单次计划，并只采用当前持久会话绑定。"""
    runtime = SimpleNamespace(context=context, tool_call_id="single-run")
    upsert = schedules.upsert_scheduled_task.coroutine
    wall = (utc_now() + timedelta(days=1)).astimezone(timezone(timedelta(hours=8))).replace(microsecond=0)
    with pytest.raises(ToolException, match="at"):
        await upsert(runtime, name="单次", prompt="核对库存", at=wall.replace(tzinfo=None).isoformat(), target="this_session")
    with pytest.raises(ToolException, match="at"):
        await upsert(runtime, name="单次", prompt="核对库存", at=wall.isoformat(), cron_expression="0 9 * * *", timezone="Asia/Shanghai")
    receipt = await upsert(runtime, name="单次", prompt="核对库存", at=wall.isoformat(), target="this_session")
    assert receipt["cron_expression"] is None
    assert receipt["at"] == wall.isoformat()
    assert receipt["next_run_at_local"] == wall.isoformat()
    assert receipt["status"] == "active"
    assert receipt["target"] == "this_session" and receipt["target_thread_id"] == context.thread_id

    updated = await upsert(runtime, job_id=receipt["job_id"], name="更新单次")
    assert updated["name"] == "更新单次"
    assert updated["target_thread_id"] == context.thread_id
    assert updated["at"] == receipt["at"]
    async with manager.AsyncSession() as db:
        job = await db.get(ScheduledAgentJob, receipt["job_id"])
        assert job.to_dict()["target_thread_id"] == context.thread_id and job.next_run_at == wall
    await schedules.delete_scheduled_task.coroutine(receipt["job_id"], runtime)


async def _assert_lease_expires_while_waiting(manager, job_id, runtime):
    """租约在等待任务锁时到期，工具事务回滚已经 flush 的修改。"""
    async with manager.AsyncSession() as blocker:
        run = await blocker.get(AgentRun, runtime.context.run_id)
        run.lease_expires_at = utc_now() + timedelta(seconds=2)
        await blocker.commit()
        await blocker.get(ScheduledAgentJob, job_id, with_for_update=True)
        task = asyncio.create_task(schedules.pause_scheduled_task.coroutine(job_id, runtime))
        try:
            async with asyncio.timeout(5):
                while not await blocker.scalar(
                    text("SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))")
                ):
                    if task.done():
                        await task
                        pytest.fail("暂停没有等待任务锁")
                    await asyncio.sleep(0.01)
            # 在释放任务锁之前确认数据库时钟已经超过本次租约。
            await blocker.execute(
                text("SELECT pg_sleep(GREATEST(0, extract(epoch FROM (:expiry - clock_timestamp()))))"), {"expiry": run.lease_expires_at}
            )
            await blocker.commit()
            with pytest.raises(ToolException, match="有效运行会话"):
                await task
            assert (await blocker.get(ScheduledAgentJob, job_id, populate_existing=True)).enabled
            run.lease_expires_at = utc_now() + timedelta(minutes=5)
            await blocker.commit()
        finally:
            await blocker.rollback()
            await asyncio.gather(task, return_exceptions=True)


async def _assert_competing_manual_request(manager, winner_id, other_id):
    """另一个任务争用尚未提交的手动请求 ID，只能读到冲突。"""
    request_id = "concurrent-manual"
    run_id = build_stable_id("scheduled-run", f"owner:manual:{request_id}")
    async with manager.AsyncSession() as winner, manager.AsyncSession() as other:
        winner.add(
            ScheduledAgentRun(
                id=run_id,
                job_id=winner_id,
                thread_id="winning-thread",
                trigger="manual",
                occurrence_key=f"manual:{request_id}",
                scheduled_for=utc_now(),
                project_id="current",
                agent_slug="agent",
                session_title="并发试跑",
                prompt="检查",
                tool_approval_mode="default",
                status="skipped",
            )
        )
        await winner.flush()
        user = await other.scalar(select(User).where(User.uid == "owner"))
        pid = await other.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(run_scheduled_job_now(user=user, db=other, job_id=other_id, request_id=request_id))
        try:
            async with asyncio.timeout(5):
                while not await winner.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}):
                    if task.done():
                        await task
                        pytest.fail("并发试跑未等待请求 ID 的提交")
                    await asyncio.sleep(0.01)
            await winner.commit()
            with pytest.raises(StateConflictError, match="其他立即运行意图"):
                await task
            assert (await other.get(ScheduledAgentRun, run_id)).job_id == winner_id
        finally:
            await winner.rollback()
            await asyncio.gather(task, return_exceptions=True)
