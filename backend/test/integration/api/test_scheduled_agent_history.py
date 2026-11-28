"""定时任务历史通过真实 HTTP 和隔离 PostgreSQL 验证。"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import event

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.routers.schedules import scheduled_agents
from yuxi.modules.agents.input_messages import build_chat_input_message, serialize_input_message
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.scheduled_tasks import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.scheduled_tasks import ScheduledAgentRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.services.scheduled_tasks import build_stable_id
from yuxi.modules.identity.models import Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.workspace.models import Project
from yuxi.shared.datetime import utc_now
from yuxi.shared.hashing import json_intent_hash

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_history_pages_all_occurrences_and_enforces_owner(monkeypatch):
    """同时间记录稳定分页，失败、跳过及排队记录保留，其他用户不可读取。"""
    async with isolated_audit_store(monkeypatch) as (_manager, sessions):
        now = utc_now()
        async with sessions() as db:
            department = Department(name="历史测试部门")
            db.add(department)
            await db.flush()
            owner = User(uid="history-owner", username="history-owner", password_hash="fixture", department_id=department.id)
            other = User(uid="history-other", username="history-other", password_hash="fixture", department_id=department.id)
            db.add_all([owner, other])
            await db.flush()
            headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(owner.id), 'auth_method': 'password'})}"}
            other_headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(other.id), 'auth_method': 'password'})}"}
            project = Project(
                id="history-project", uid=owner.uid, selection_status="implicit", workdir_path="test/history", directory_mode="managed"
            )
            db.add(project)
            await db.flush()
            job = ScheduledAgentJob(
                id="history-job",
                uid=owner.uid,
                creation_request_id="history-request",
                creation_intent_hash="0" * 64,
                project_id=project.id,
                agent_slug="chatbot",
                name="历史任务",
                prompt="fixture",
                cron_expression="0 9 * * *",
                timezone="Legacy/Removed",
                enabled=True,
                next_run_at=now,
            )
            db.add(job)
            await db.flush()
            records = []
            for index in range(25):
                record = ScheduledAgentRun(
                    id=f"history-run-{index:02}",
                    job_id=job.id,
                    input_id=f"history-input-{index}",
                    thread_id=f"history-thread-{index}",
                    occurrence_key=f"history-{index}",
                    scheduled_for=now - timedelta(days=index // 5),
                    project_id=project.id,
                    agent_slug="chatbot",
                    session_title=job.name,
                    prompt="fixture",
                    tool_approval_mode="default",
                    trigger="manual" if index % 2 else "scheduled",
                    status="failed" if index % 2 else "skipped",
                    error_message=f"历史错误 {index}",
                )
                db.add(record)
                records.append(record)
            queued = records[4]
            manual_request = "history-wait-cancel"
            queued.trigger, queued.occurrence_key = "manual", f"manual:{manual_request}"
            queued.id = build_stable_id("scheduled-run", f"{owner.uid}:manual:{manual_request}")
            thread = Session(thread_id=queued.thread_id, uid=owner.uid, project_id=project.id, agent_id="chatbot")
            db.add(thread)
            await db.flush()
            accepted = await AgentInputRepository(db).create(
                input_id=queued.input_id,
                thread_id=queued.thread_id,
                uid=owner.uid,
                app_id=None,
                agent_slug="chatbot",
                kind="follow_up",
                messages=[serialize_input_message(build_chat_input_message("fixture"))],
                source="scheduled_agent",
                channel="worker",
            )
            queued.status = "submitted"
            queued.error_message = None
            await db.commit()
            expected = [record.id for record in sorted(records, key=lambda record: (record.scheduled_for, record.id), reverse=True)]

        app = FastAPI()
        app.include_router(scheduled_agents, prefix="/api")
        path = "/api/scheduled-tasks/history-job/runs"
        async with serve_http(app) as client:
            statements = []

            def capture(_conn, _cursor, statement, *_args):
                """记录列表请求实际访问的表。"""
                statements.append(statement.lower())

            event.listen(_manager.async_engine.sync_engine, "before_cursor_execute", capture)
            try:
                response = await client.get("/api/scheduled-tasks", headers=headers)
                assert response.status_code == 200, response.text
                definitions = response.json()["jobs"]
                assert [job["id"] for job in definitions] == ["history-job"]
                assert "runs" not in definitions[0]
                assert all("scheduled_agent_runs" not in sql for sql in statements)
                definition = definitions[0]
                assert definition["timezone"] == "Legacy/Removed"
                assert definition["next_run_at"] == now.isoformat().replace("+00:00", "Z")
                assert definition["next_run_at_local"] is None and definition["status"] == "active"
            finally:
                event.remove(_manager.async_engine.sync_engine, "before_cursor_execute", capture)
            paused = await client.patch("/api/scheduled-tasks/history-job", headers=headers, json={"enabled": False})
            assert paused.status_code == 200, paused.text
            assert paused.json()["status"] == "paused"
            async with sessions() as db:
                stored = await db.get(ScheduledAgentJob, "history-job")
                assert (stored.enabled, stored.timezone, stored.next_run_at) == (False, "Legacy/Removed", now)
            pages = []
            for offset in (0, 10, 20):
                response = await client.get(path, params={"limit": 10, "offset": offset}, headers=headers)
                assert response.status_code == 200, response.text
                payload = response.json()
                assert (payload["total"], payload["limit"], payload["offset"]) == (25, 10, offset)
                pages.extend(payload["items"])
            assert [record["id"] for record in pages] == expected
            assert len({record["id"] for record in pages}) == 25
            queued_result = next(record for record in pages if record["id"] == queued.id)
            assert queued_result["status"] == "queued"
            assert queued_result["session_available"] is True
            assert queued_result["thread_id"] == queued.thread_id
            failed = next(record for record in pages if record["id"] == "history-run-01")
            assert (failed["status"], failed["error_message"], failed["session_available"]) == ("failed", "历史错误 1", False)
            assert (await client.get(path, params={"offset": 100}, headers=headers)).json()["items"] == []
            assert (await client.get(path, headers=other_headers)).status_code == 404
            async with sessions() as db:
                rows, total = await ScheduledAgentRepository(db).list_run_history("history-job", other.uid, limit=10, offset=0)
                assert rows == [] and total == 0
            assert (await client.get(path.replace("history-job", "missing-job"), headers=headers)).status_code == 404
            assert (await client.get(path)).status_code == 401
            for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
                assert (await client.get(path, params=params, headers=headers)).status_code == 422
            async with sessions() as db:
                turn_repo = AgentTurnRepository(db)
                turn = await turn_repo.create(turn_id="history-turn", thread_id=queued.thread_id, uid=owner.uid, app_id=None)
                run = await AgentRunRepository(db).create_run(
                    run_id="history-attempt",
                    thread_id=thread.thread_id,
                    agent_slug=thread.agent_id,
                    uid=owner.uid,
                    turn_id=turn.id,
                    session_record_id=thread.id,
                    input_payload={},
                    source="scheduled_agent",
                    channel="worker",
                )
                await turn_repo.set_current(turn, run_id=run.id)
                await AgentInputRepository(db).consume(inputs=[await db.merge(accepted)], turn_id=turn.id, run_id=run.id)
                run.status, run.error_message = "interrupted", "等待审批"
                await turn_repo.set_waiting(turn, run_id=run.id, waitpoint={"kind": "approval", "run_id": run.id})
                for status in ("waiting", "cancelling", "cancelled"):
                    if status == "cancelling":
                        await turn_repo.set_cancelling(turn)
                    elif status == "cancelled":
                        await turn_repo.set_terminal(turn, status=status)
                    await db.commit()
                    tool_rows = await ScheduledAgentRepository(db).recent_run_summaries(owner.uid, thread, job.id, 25)
                    tool_row = next(item for item in tool_rows if item["occurrence_id"] == queued.id)
                    history = (await client.get(path, params={"limit": 25}, headers=headers)).json()
                    item = next(item for item in history["items"] if item["id"] == queued.id)
                    replay = (
                        await client.post("/api/scheduled-tasks/history-job/run-now", headers=headers, json={"request_id": manual_request})
                    ).json()
                    assert item["status"] == tool_row["status"] == replay["status"] == status
                    if status == "cancelled":
                        assert item["completed_at"] and item["error_message"] is None
            async with sessions() as db:
                saved = await db.get(ScheduledAgentJob, "history-job")
                saved.deleted_at = now
                await db.commit()
            assert (await client.get(path, headers=headers)).status_code == 404


async def test_periodic_to_once_preserves_iana_timezone(monkeypatch):
    """页面的差量 PATCH 保留命名时区和绝对时刻。"""
    async with isolated_audit_store(monkeypatch) as (_, sessions):
        async with sessions.begin() as db:
            department = Department(name="计划测试部门")
            db.add(department)
            await db.flush()
            user = User(uid="plans-owner", username="plans-owner", password_hash="fixture", department_id=department.id)
            db.add(user)
            await db.flush()
            headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(user.id), 'auth_method': 'password'})}"}
            db.add(
                Agent(
                    slug="plans-agent", backend_id="ChatbotAgent", name="Pilot", created_by=user.uid, visibility="private", share_config={}
                )
            )
            db.add(
                Project(
                    id="plans-project", uid=user.uid, selection_status="selectable", workdir_path="test/plans", directory_mode="managed"
                )
            )

        app = FastAPI()
        app.include_router(scheduled_agents, prefix="/api")
        path = "/api/scheduled-tasks"
        intent = {
            "project_id": "plans-project",
            "agent_slug": "plans-agent",
            "name": "核对库存",
            "prompt": "测试计划",
            "tool_approval_mode": "default",
            "model_spec": None,
            "cron_expression": "30 9 * * *",
            "timezone": "America/New_York",
            "enabled": True,
        }
        fields = {**intent, "target": "new_once", "request_id": "plans-request"}
        async with serve_http(app) as client:
            rejected = await client.post(path, headers=headers, json={**fields, "reuse_session": True})
            assert rejected.status_code == 422
            created = await client.post(path, headers=headers, json=fields)
            assert created.status_code == 200, created.text
            job = created.json()
            assert job["target"] == "new_once" and "reuse_session" not in job
            async with sessions.begin() as db:
                stored = await db.get(ScheduledAgentJob, job["id"])
                assert stored.creation_intent_hash == json_intent_hash({**intent, "target": "new_once"})

            replay = await client.post(path, headers=headers, json=fields)
            assert replay.status_code == 200, replay.text
            assert (replay.json()["id"], replay.json()["target_thread_id"]) == (job["id"], job["target_thread_id"])
            job_path = f"{path}/{job['id']}"
            assert (await client.patch(job_path, headers=headers, json={"reuse_session": True})).status_code == 422

            for local, utc in (
                ("2099-07-15T09:30:00-04:00", datetime(2099, 7, 15, 13, 30, tzinfo=UTC)),
                ("2099-12-15T09:30:00-05:00", datetime(2099, 12, 15, 14, 30, tzinfo=UTC)),
            ):
                patch = await client.patch(job_path, headers=headers, json={"at": local, "cron_expression": None})
                assert patch.status_code == 200, patch.text
                assert patch.json()["at"] == local
                async with sessions() as db:
                    stored = await db.get(ScheduledAgentJob, job["id"])
                    assert (stored.timezone, stored.cron_expression, stored.run_at, stored.next_run_at) == (
                        "America/New_York",
                        None,
                        utc,
                        utc,
                    )
