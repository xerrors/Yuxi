"""在真实 PostgreSQL 上验证定时计划的绑定、时间和领取。"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import yuxi.modules.agents.services.scheduled_tasks as service
from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.scheduled_tasks import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.identity.models import User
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
            for at in ("2030-06-01T09:15:00", "2030-06-01", "2029-06-01T17:15:00+08:00"):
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
