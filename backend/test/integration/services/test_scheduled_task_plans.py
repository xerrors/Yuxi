"""在真实 PostgreSQL 上验证定时计划的绑定、时间和领取。"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

import yuxi.modules.schedules.service as service
from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.identity.models import User
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.workspace.models import Project
from yuxi.shared.errors import InvalidInputError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_once_bound_to_original_session_survives_edit_and_concurrent_claim(monkeypatch):
    """A 创建后 B 只改名称，到期并发领取只产生一份绑定 A 的触发快照。"""
    schema, admin, engine, manager = await create_isolated_manager("schedule_once")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime(2030, 6, 1, tzinfo=UTC)
    monkeypatch.setattr(service, "utc_now", lambda: now)
    due = datetime(2030, 6, 1, 9, 15, tzinfo=UTC)
    fields = {
        "request_id": "once-bound-a",
        "name": "Original",
        "prompt": "请检查库存",
        "project_id": "project",
        "agent_slug": "agent",
        "at": "2030-06-01T17:15:00+08:00",
        "target": "this_session",
    }
    try:
        await create_business_tables(manager)
        async with sessions.begin() as db:
            user = User(uid="owner", username="owner", password_hash="unused")
            db.add(user)
            await db.flush()
            db.add(Agent(slug="agent", backend_id="ChatbotAgent", name="Pilot", created_by=user.uid, visibility="private", share_config={}))
            for project in ("project", "other"):
                db.add(
                    Project(
                        id=project,
                        uid=user.uid,
                        name=project,
                        workdir_path=project,
                        directory_mode="managed",
                        selection_status="selectable",
                    )
                )
            await db.flush()
            thread_a = Session(thread_id="a", uid=user.uid, agent_id="agent", project_id="project")
            thread_b = Session(thread_id="b", uid=user.uid, agent_id="agent", project_id="project")
            db.add_all([thread_a, thread_b])
            await db.flush()
            child = Session(
                thread_id="child",
                tree_root_thread_id="a",
                parent_thread_id="a",
                cooperation_name="child",
                cooperation_path="/root/child",
                uid=user.uid,
                agent_id="agent",
                project_id="project",
            )
            db.add(child)
            await db.flush()
            for caller in (None, child):
                with pytest.raises(InvalidInputError, match="个人根会话"):
                    await service.create_scheduled_job(user=user, db=db, data=fields, agent_session=caller)
            for at in ("2030-06-01T09:15:00", "2030-06-01"):
                with pytest.raises(InvalidInputError, match="at 必须"):
                    await service.create_scheduled_job(user=user, db=db, data={**fields, "at": at}, agent_session=thread_a)
            with pytest.raises(InvalidInputError, match="只能指定一项"):
                await service.create_scheduled_job(
                    user=user, db=db, data={**fields, "cron_expression": "15 9 * * *"}, agent_session=thread_a
                )
            original = await service.create_scheduled_job(user=user, db=db, data=fields, agent_session=thread_a)
            with pytest.raises(StateConflictError, match="其他定时任务创建意图"):
                await service.create_scheduled_job(user=user, db=db, data=fields, agent_session=thread_b)
        job_id = original["id"]
        assert {key: original[key] for key in ("target", "target_thread_id", "at", "status", "next_run_at", "next_run_at_local")} == {
            "target": "this_session",
            "target_thread_id": "a",
            "at": "2030-06-01T17:15:00+08:00",
            "status": "active",
            "next_run_at": "2030-06-01T09:15:00Z",
            "next_run_at_local": "2030-06-01T17:15:00+08:00",
        }

        # 未提交的创建与明确的过期回执需要使用同一把锁。
        elapsed = {**fields, "request_id": "elapsed-uncommitted", "at": "2030-06-01T00:01:00Z"}
        async with sessions() as first, sessions() as retry:
            await first.scalar(select(User).where(User.uid == user.uid).with_for_update(key_share=True))
            pid = await retry.scalar(text("SELECT pg_backend_pid()"))
            attempt = asyncio.create_task(service.create_scheduled_job(user=user, db=retry, data=elapsed, agent_session=thread_a))
            try:
                async with asyncio.timeout(5):
                    while not await first.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
                        assert not attempt.done()
                        await asyncio.sleep(0.01)
                now += timedelta(minutes=2)
                await first.commit()
                with pytest.raises(InvalidInputError) as rejected:
                    await attempt
                assert rejected.value.code == "schedule_create_time_elapsed"
            finally:
                await first.rollback()
                await asyncio.gather(attempt, return_exceptions=True)
        async with sessions() as db:
            assert await db.scalar(select(ScheduledAgentJob).where(ScheduledAgentJob.creation_request_id == elapsed["request_id"])) is None

        async with sessions.begin() as db:
            changed = await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"name": "Renamed"}, agent_session=thread_b)
            assert changed["target_thread_id"] == "a"
            assert changed["next_run_at"] == original["next_run_at"]
            paused = await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"enabled": False}, agent_session=thread_b)
            assert paused["status"] == "paused" and paused["next_run_at_local"] is None
        async with sessions() as db:
            assert await service._claim_due_run(db=db, now=due) is None

        async with sessions.begin() as db:
            with pytest.raises(InvalidInputError, match="不能更改项目"):
                async with db.begin_nested():
                    await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"project_id": "other"})
            resumed = await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"enabled": True}, agent_session=thread_b)
            assert resumed["next_run_at_local"] == original["at"] and resumed["status"] == "active"

        async def claim():
            async with sessions() as db:
                return await service._claim_due_run(db=db, now=due)

        claims = await asyncio.gather(claim(), claim(), claim())
        assert sum(item is not None for item in claims) == 1
        now = due + timedelta(seconds=1)
        async with sessions.begin() as db:
            job = await db.get(ScheduledAgentJob, job_id)
            assert job.next_run_at is None and job.enabled and job.to_dict()["status"] == "ended"
            assert (job.trigger_count, job.max_trigger_count) == (1, None)
            assert job.to_dict()["enabled"] is False and job.to_dict()["at"] == original["at"]
            [occurrence] = await db.scalars(select(ScheduledAgentRun).where(ScheduledAgentRun.job_id == job_id))
            assert (occurrence.thread_id, occurrence.target, occurrence.session_title, occurrence.scheduled_for) == (
                "a",
                "this_session",
                "Renamed",
                due,
            )
            replay = await service.create_scheduled_job(user=user, db=db, data=fields, agent_session=thread_a)
            assert replay["id"] == job_id and replay["status"] == "ended"
            with pytest.raises(StateConflictError, match="单次任务已结束"):
                await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"enabled": True}, agent_session=thread_b)
            rearmed = await service.update_scheduled_job(
                job_id=job_id,
                user=user,
                db=db,
                data={"target": "this_session", "at": "2030-06-01T19:00:00+09:00"},
                agent_session=thread_b,
            )
            assert rearmed["status"] == "active" and rearmed["target_thread_id"] == "b"
            assert rearmed["next_run_at"] == "2030-06-01T10:00:00Z"
            await db.refresh(occurrence)
            assert occurrence.thread_id == "a"

            dedicated = await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"target": "new_once"})
            assert dedicated["target"] == "new_once" and dedicated["target_thread_id"] not in (None, "a", "b")
            await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"target": "this_session"}, agent_session=thread_b)
            detached = await service.update_scheduled_job(job_id=job_id, user=user, db=db, data={"target": "new"})
            assert (detached["target"], detached["target_thread_id"]) == ("new", None)
        assert await claim() is None
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def test_script_plan_checks_before_dispatch_and_counts_only_distinct_hits(monkeypatch, tmp_path):
    """真实 PG 和后台作业消费路径只为唯一命中产生可派发意图。"""
    import json
    import os

    import psycopg
    from langchain_core.messages import convert_to_openai_messages
    from psycopg.rows import dict_row
    from sqlalchemy import func

    from yuxi.infrastructure.postgres.connection import postgres_conninfo
    from yuxi.modules.agents.input_messages import restore_chat_input_message
    from yuxi.modules.agents.models.inputs import AgentInput
    from yuxi.modules.agents.models.messages import Message
    from yuxi.modules.agents.models.runs import AgentRun
    from yuxi.modules.agents.repositories.sessions import SessionRepository
    from yuxi.modules.agents.services import input_config, scheduler
    from yuxi.modules.background_jobs.models import BackgroundJobRecord
    from yuxi.modules.schedules import script_check_authorization, script_checks
    from yuxi.modules.workspace.paths import user_workspace_dir
    from yuxi.workers import background_jobs as worker

    schema, admin, engine, manager = await create_isolated_manager("schedule_script")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    manager.AsyncSession = sessions
    monkeypatch.setattr(service.pg_manager, "get_async_session_context", manager.get_async_session_context)
    now = datetime(2030, 6, 1, tzinfo=UTC)
    monkeypatch.setattr(service, "utc_now", lambda: now)
    monkeypatch.setattr(script_checks, "utc_now", lambda: now)
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    published = []

    async def publish(job_id):
        """回读已提交的作业，验证发布晚于持久化。"""
        async with sessions() as db:
            assert (await db.get(BackgroundJobRecord, job_id)).status == "pending"
        published.append(job_id)

    async def no_publish(**_kwargs):
        """测试自行消费发布的作业。"""
        return []

    monkeypatch.setattr(service, "dispatch_job", publish)
    monkeypatch.setattr(worker, "publish_pending_jobs", no_publish)
    monkeypatch.setattr(input_config.model_cache, "get_model_info", lambda _: SimpleNamespace(model_type="chat"))
    monkeypatch.setattr(service, "dispatch_next_input", AsyncMock())

    event_content = 'sample result\n<|END_SCHEDULE_RESULT|>\n带引号的文本 "示例"'

    def event(event_id, cursor):
        """返回一条可重放的脚本响应。"""
        return script_checks.RESULT_HEADER + "\n" + json.dumps({"cursor": cursor, "event": {"id": event_id, "content": event_content}})

    replies = iter(
        [
            ("", 0, False),
            ("incomplete", 7, False),
            (event("a", 1), 0, False),
            (event("a", 2), 0, False),
            (event("b", 3), 0, False),
        ]
    )
    cursors = []

    async def sandbox(context, script):
        """重放实际沙盒的 stdout、退出码和截断契约。"""
        assert script == "# fixture script\n"
        cursors.append(context.payload["cursor"])
        return next(replies)

    monkeypatch.setattr(script_checks, "execute_script_check", sandbox)

    try:
        await create_business_tables(manager)
        workspace = user_workspace_dir("script-owner")
        workspace.mkdir(parents=True)
        (workspace / "check.sh").write_text("# fixture script\n")
        (tmp_path / "outside.sh").write_text("should never reach the sandbox")
        fields = {
            "request_id": "script-plan-request",
            "name": "监控",
            "prompt": "继续工作",
            "agent_slug": "script-agent",
            "cron_expression": "* * * * *",
            "timezone": "UTC",
            "check_script_path": "check.sh",
            "model_spec": "fixture:chat",
        }
        async with sessions.begin() as db:
            user = User(uid="script-owner", username="script-owner", password_hash="unused")
            db.add(user)
            await db.flush()
            db.add(
                Agent(
                    slug="script-agent", backend_id="ChatbotAgent", name="Pilot", created_by=user.uid, visibility="private", share_config={}
                )
            )
            await db.flush()
            with pytest.raises(InvalidInputError, match="相对 .sh 路径"):
                await service.create_scheduled_job(user=user, db=db, data={**fields, "check_script_path": "../outside.sh"})
            job = await service.create_scheduled_job(user=user, db=db, data=fields)
            assert job["max_trigger_count"] is None
            await service.update_scheduled_job(job_id=job["id"], user=user, db=db, data={"check_script_path": None})
            with_script = await service.update_scheduled_job(
                job_id=job["id"], user=user, db=db, data={"check_script_path": fields["check_script_path"]}
            )
            assert with_script["max_trigger_count"] is None
        monkeypatch.setattr(service, "BACKGROUND_JOB_DEFAULT_TIMEOUT_SECONDS", 30)
        now += timedelta(minutes=1)
        async with sessions() as db:
            queued_check = await service._claim_due_run(db=db, now=now)
        check_id = published[-1]
        async with sessions.begin() as db:
            background = await db.get(BackgroundJobRecord, check_id)
            background.status, background.worker_id = "running", "fixture-owner"
            background.started_at = datetime.now(UTC)
            background.lease_expires_at = background.started_at + timedelta(minutes=5)
            assert background.timeout_seconds == 30

        def connect():
            """用真实同步连接读取隔离的计划和作业租约。"""
            return psycopg.connect(postgres_conninfo(os.environ["POSTGRES_URL"]), row_factory=dict_row, options=f"-csearch_path={schema}")

        monkeypatch.setattr(script_check_authorization, "connect_postgres", connect)
        assert script_check_authorization.resolve_authorized_check_uid(check_id, "fixture-owner", background.payload["digest"]) == user.uid
        assert script_check_authorization.resolve_authorized_check_uid(check_id, "fixture-owner", "0" * 64) is None
        async with sessions.begin() as db:
            await service.update_scheduled_job(job_id=job["id"], user=user, db=db, data={"enabled": False})
            await service.update_scheduled_job(job_id=job["id"], user=user, db=db, data={"enabled": True})
        assert script_check_authorization.resolve_authorized_check_uid(check_id, "fixture-owner", background.payload["digest"]) is None
        async with sessions.begin() as db:
            assert not await service.ScheduledAgentRepository(db).has_active_run(job["id"])
            background = await db.get(BackgroundJobRecord, check_id)
            background.status, background.worker_id, background.lease_expires_at = "pending", None, None
        await worker.process_background_job({"worker_id": "script-test"}, check_id)
        async with sessions() as db:
            assert (await db.get(ScheduledAgentRun, queued_check.id)).status == "check_cancelled"
            assert (await db.get(ScheduledAgentJob, job["id"])).trigger_count == 0
            assert not cursors

        async def change_script_during_check(context, script):
            """保存期间换掉脚本再换回，旧检查的结果仍应作废。"""
            path = workspace / "check.sh"
            for source in ("# replacement script\n", script):
                path.write_text(source)
                async with sessions.begin() as db:
                    await service.update_scheduled_job(job_id=job["id"], user=user, db=db, data={"check_script_path": "check.sh"})
            return event("stale", 100), 0, False

        async with sessions() as db:
            stale_check = await service.run_scheduled_job_now(job_id=job["id"], request_id="stale-check", user=user, db=db)
        with monkeypatch.context() as during_check:
            during_check.setattr(script_checks, "execute_script_check", change_script_during_check)
            await worker.process_background_job({"worker_id": "script-test"}, published[-1])
        async with sessions() as db:
            occurrence = await db.get(ScheduledAgentRun, stale_check["id"])
            stored = await db.get(ScheduledAgentJob, job["id"])
            assert occurrence.status == "check_cancelled"
            assert occurrence.error_message == "检查脚本已更改"
            assert (stored.trigger_count, stored.check_cursor) == (0, None)

        (workspace / "check.sh").unlink()
        (workspace / "check.sh").symlink_to(tmp_path / "outside.sh")
        for index, (status, count, cursor) in enumerate(
            [
                ("check_failed", 0, None),
                ("check_failed", 0, None),
                ("check_skipped", 0, None),
                ("check_failed", 0, None),
                ("dispatching", 1, 1),
                ("check_skipped", 1, 2),
                ("dispatching", 2, 3),
            ]
        ):
            now += timedelta(minutes=1)
            async with sessions() as db:
                run = await service._claim_due_run(db=db, now=now)
                assert run.status == "checking"
            await worker.process_background_job({"worker_id": "script-test"}, published[-1])
            # 重放同一次 ARQ 投递不追加检查或触发。
            await worker.process_background_job({"worker_id": "script-test"}, published[-1])
            async with sessions.begin() as db:
                stored = await db.get(ScheduledAgentJob, job["id"])
                occurrence = await db.get(ScheduledAgentRun, run.id)
                assert (occurrence.status, stored.trigger_count, stored.check_cursor) == (status, count, cursor), occurrence.error_message
                assert await db.scalar(select(func.count()).select_from(AgentInput)) == 0
                assert await db.scalar(select(func.count()).select_from(AgentRun)) == 0
                if index == 0:
                    (workspace / "check.sh").unlink()
                    (workspace / "check.sh").write_text("modified since approval")
                if index == 1:
                    assert occurrence.error_message == "检查脚本内容已更改，请重新保存脚本路径"
                    (workspace / "check.sh").write_text("# fixture script\n")
                    await service.update_scheduled_job(job_id=job["id"], user=user, db=db, data={"max_trigger_count": 2})
                if status == "dispatching":
                    assert occurrence.prompt == fields["prompt"]
                    assert occurrence.script_event_content == event_content
                    assert occurrence.trigger == "scheduled" and occurrence.display_trigger == "script"
                    # 模拟会话已完成，以便检验下一轮检查和游标。最后一次保留给派发器。
                    if count == 1:
                        occurrence.status = "completed"
                        (workspace / "check.sh").rename(workspace / "renamed.sh")
                        changed = await service.update_scheduled_job(
                            job_id=job["id"], user=user, db=db, data={"check_script_path": "renamed.sh"}
                        )
                        assert changed["check_script_path"] == "renamed.sh"
                        assert stored.check_cursor == 1
        assert cursors == [None, None, None, 1, 2]
        now += timedelta(minutes=5)
        async with sessions() as db:
            assert await service._claim_due_run(db=db, now=now) is None
            stored = await db.get(ScheduledAgentJob, job["id"])
            assert stored.to_dict()["status"] == "ended"
            repo = service.ScheduledAgentRepository(db)
            [pending] = await repo.list_dispatching_runs(now=now, before=now)
            assert pending.id == run.id and pending.error_message is None
        async with sessions.begin() as db:
            await service.update_scheduled_job(job_id=job["id"], user=user, db=db, data={"enabled": False})
        result = await service.dispatch_scheduled_run(scheduled_run_id=run.id)
        assert result["input_id"] and result["thread_id"]
        async with sessions.begin() as db:
            item = await db.get(AgentInput, result["input_id"])
            assert item.source == "scheduled_agent" and item.external_id == run.id
            [raw_input] = item.messages
            assert raw_input["role"] == "user"
            thread = await SessionRepository(db).lock_session_by_thread_id(result["thread_id"])
            assert await scheduler.claim_next_input(db=db, agent_session=thread)
            message = await db.scalar(select(Message).where(Message.source_input_id == item.id))
            restored = restore_chat_input_message(
                content=message.content,
                image_content=message.image_content,
                metadata={**message.extra_metadata, "message_id": message.id},
            )
            [instruction] = convert_to_openai_messages([restored.require_langchain_message()])
            assert instruction["role"] == "user"
            assert instruction["content"] == message.content == raw_input["content"][0]["text"]
            prompt, script_result = instruction["content"].split("\n<|SCHEDULE_RESULT|>\n")
            payload, end = script_result.split("\n<|END_SCHEDULE_RESULT|>")
            assert f"\n\n{fields['prompt']}\n\n" in prompt
            assert end == "" and json.loads(payload) == event_content
            repo = service.ScheduledAgentRepository(db)
            scope = SimpleNamespace(project_id=None, agent_id="script-agent")
            [execution] = await repo.recent_run_summaries(user.uid, scope, job["id"], 1, kind="execution")
            assert (execution["occurrence_id"], execution["phase"], execution["source"]) == (run.id, "execution", "scheduled")
            history = await repo.recent_run_summaries(user.uid, scope, job["id"], 20, kind="check")
            assert any(row["occurrence_id"] == queued_check.id and row["status"] == "cancelled" for row in history)
            assert all(row["phase"] == "check" for row in history)
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def test_plan_migration_preserves_existing_schedule():
    """迁移保留 v10 计划和运行记录，并放开新建类目标的项目选择。"""
    from sqlalchemy.exc import IntegrityError

    from yuxi.migrations.planned_tasks import upgrade

    schema, admin, engine, manager = await create_isolated_manager("plan_migration")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE yuxi_schema_migrations (domain text, version integer, applied_at timestamptz)"))
            await conn.execute(text("INSERT INTO yuxi_schema_migrations VALUES ('business',10,now()), ('knowledge',2,now())"))
            await conn.execute(
                text("""
                CREATE TABLE scheduled_agent_jobs (
                    id text PRIMARY KEY, cron_expression text, run_at timestamptz, next_run_at timestamptz, enabled boolean DEFAULT true,
                    target text NOT NULL DEFAULT 'new', project_id text NOT NULL DEFAULT 'stored-project',
                    CONSTRAINT ck_scheduled_agent_jobs_timing CHECK (
                        (cron_expression IS NOT NULL AND run_at IS NULL AND next_run_at IS NOT NULL) OR
                        (cron_expression IS NULL AND run_at IS NOT NULL AND (next_run_at IS NULL OR next_run_at = run_at))
                    )
                )
            """)
            )
            await conn.execute(
                text("INSERT INTO scheduled_agent_jobs (id,cron_expression,next_run_at) VALUES ('old','0 7 * * *','2030-06-01T07:00:00Z')")
            )
            await conn.execute(
                text("""
                CREATE TABLE scheduled_agent_runs (
                    id text, job_id text REFERENCES scheduled_agent_jobs(id),
                    target text NOT NULL DEFAULT 'new', project_id text NOT NULL DEFAULT 'stored-project',
                    status text NOT NULL DEFAULT 'failed'
                )
                """)
            )
            await conn.execute(text("INSERT INTO scheduled_agent_runs (id, job_id) VALUES ('run','old')"))
        await upgrade(manager)
        await upgrade(manager)
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT version FROM yuxi_schema_migrations WHERE domain='business'")) == 11
            assert tuple(
                (
                    await conn.execute(
                        text("""
                SELECT cron_expression, check_script_path, scheduled_agent_runs.id, scheduled_agent_runs.status,
                       scheduled_agent_jobs.project_id, scheduled_agent_runs.project_id, script_event_content
                FROM scheduled_agent_jobs JOIN scheduled_agent_runs ON job_id = scheduled_agent_jobs.id
            """)
                    )
                ).one()
            ) == ("0 7 * * *", None, "run", "dispatch_failed", "stored-project", "stored-project", None)
            for table in ("scheduled_agent_jobs", "scheduled_agent_runs"):
                with pytest.raises(IntegrityError, match="bound_project"):
                    async with conn.begin_nested():
                        await conn.execute(text(f"UPDATE {table} SET target='this_session', project_id=NULL"))
                await conn.execute(text(f"UPDATE {table} SET project_id=NULL"))
                assert await conn.scalar(text(f"SELECT project_id IS NULL FROM {table}")) is True
    finally:
        await drop_isolated_schema(schema, admin, engine)
