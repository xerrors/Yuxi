"""定时任务历史通过真实 HTTP 和隔离 PostgreSQL 验证。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from sqlalchemy import event, select

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.schedules import scheduled_agents
from yuxi.modules.agents.input_messages import build_chat_input_message, serialize_input_message
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.services import input_config, inputs
from yuxi.modules.identity.models import Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.modules.identity.services.api_keys import create_api_key
from yuxi.modules.schedules import service as scheduled_tasks
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.modules.schedules.repository import ScheduledAgentRepository
from yuxi.modules.schedules.service import build_stable_id
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError
from yuxi.shared.hashing import json_intent_hash

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_personal_schedule_access_excludes_app_credentials_and_end_users(assistant_http):
    """绑定应用的 full Key 不能借普通计划向本人助理主对话派发工作。"""
    client, sessions, tokens = assistant_http
    async with sessions() as db:
        owner = await db.scalar(select(User).where(User.uid == "other-user"))
        keys = {}
        for app_id in (None, "reports"):
            key = await create_api_key(
                db, actor=owner, request_id=f"schedule-{app_id}", name="计划权限", app_id=app_id, access_level="full"
            )
            keys[app_id] = {"Authorization": "Bearer " + key["secret"]}

    path = "/api/scheduled-tasks"
    jobs = (await client.get(path, headers=keys[None])).json()["jobs"]
    assert len(jobs) == 2 and all(job["target"] == "this_session" for job in jobs)
    job = jobs[0]
    target = f"{path}/{job['id']}"
    for method, url, payload in (
        ("GET", path, None),
        (
            "POST",
            path,
            {"request_id": "app-plan", "name": "新计划", "agent_slug": job["agent_slug"], "prompt": "运行", "cron_expression": "0 8 * * *"},
        ),
        ("GET", f"{target}/runs", None),
        ("PATCH", target, {"prompt": "替换交办内容"}),
        ("POST", f"{target}/run-now", {"request_id": "untrusted-request"}),
        ("DELETE", target, None),
    ):
        denied = await client.request(method, url, headers=keys["reports"], json=payload)
        assert denied.status_code == 403, (method, url, denied.status_code)
    personal = tokens[owner.uid]
    assert (await client.get(path, headers={**personal, "X-End-User-Id": "visitor"})).status_code == 403
    assert (await client.get(path, headers=personal)).json()["jobs"] == jobs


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
            matched, legacy = records[2:4]
            matched.status, matched.script_output = "dispatching", "脚本正文"
            matched.occurrence_key = f"scheduled:{now.isoformat()}"
            legacy.trigger, legacy.occurrence_key = "scheduled", "script:legacy-history"
            queued = records[4]
            manual_request = "history-wait-cancel"
            queued.trigger, queued.occurrence_key = "manual", f"manual:{manual_request}"
            queued.script_output = "手动检查正文"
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
                assert all("script_event_content" not in sql and "agent_inputs" not in sql for sql in statements)
                definition = definitions[0]
                assert definition["pending_automatic_check"] is False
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
            execution_history = (await client.get(path, params={"kind": "execution", "limit": 1}, headers=headers)).json()
            triggers = {matched.id: ("script", "scheduled"), legacy.id: ("script", "scheduled"), queued.id: ("manual", "manual")}
            assert execution_history["total"] == len(triggers)
            assert [item["id"] for item in execution_history["items"]] == [next(item for item in expected if item in triggers)]
            assert {item["id"]: (item["trigger"], item["source"]) for item in pages if item["phase"] == "execution"} == triggers
            assert (await client.get(path, headers=other_headers)).status_code == 404
            async with sessions() as db:
                repo = ScheduledAgentRepository(db)
                summaries = await repo.recent_run_summaries(owner.uid, thread, job.id, 25, kind="execution")
                assert {item["occurrence_id"]: (item["trigger"], item["source"]) for item in summaries} == triggers
                rows, total = await repo.list_run_history("history-job", other.uid, limit=10, offset=0)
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

            now = utc_now()
            next_time = datetime.fromisoformat(job["next_run_at"])
            deadline = now + (next_time - now) / 2
            stopped = await client.patch(job_path, headers=headers, json={"ends_at": deadline.isoformat()})
            assert stopped.status_code == 200, stopped.text
            state = stopped.json()
            assert (state["status"], state["stop_reason"], state["schedule_enabled"], state["next_run_at"]) == (
                "ended",
                "deadline",
                True,
                None,
            )
            cleared_deadline = await client.patch(job_path, headers=headers, json={"ends_at": None})
            assert cleared_deadline.status_code == 200, cleared_deadline.text
            assert cleared_deadline.json()["next_run_at"] == job["next_run_at"]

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
            cleared = await client.patch(job_path, headers=headers, json={"project_id": None})
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["project_id"] is None
            assert cleared.json()["target_thread_id"] != job["target_thread_id"]
            async with sessions() as db:
                stored = await db.get(ScheduledAgentJob, job["id"])
                assert stored.project_id is None


@pytest.mark.parametrize(("target", "rebind"), [("new", False), ("new_once", False), ("new_once", True)])
async def test_plan_without_project_dispatches_to_implicit_workdir(monkeypatch, tmp_path, target, rebind):
    """HTTP 省略项目后，验证收件、目录与两种会话策略的实际结果。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(input_config.model_cache, "get_model_info", lambda _: SimpleNamespace(model_type="chat"))
    monkeypatch.setattr(inputs, "dispatch_next_input", AsyncMock())
    monkeypatch.setattr(scheduled_tasks, "dispatch_next_input", AsyncMock())
    async with isolated_audit_store(monkeypatch) as (_, sessions):
        async with sessions.begin() as db:
            department = Department(name="计划测试部门")
            db.add(department)
            await db.flush()
            owner = User(uid="plan-auto", username="plan-auto", password_hash="fixture", department_id=department.id)
            other = User(uid="plan-other", username="plan-other", password_hash="fixture", department_id=department.id)
            db.add_all([owner, other])
            await db.flush()
            headers = {"Authorization": f"Bearer {AuthUtils.create_access_token({'sub': str(owner.id), 'auth_method': 'password'})}"}
            db.add(
                Agent(
                    slug="plan-agent", backend_id="ChatbotAgent", name="Pilot", created_by=owner.uid, visibility="private", share_config={}
                )
            )
            db.add(
                Project(
                    id="foreign-project",
                    uid=other.uid,
                    workdir_path="test/private",
                    directory_mode="managed",
                    selection_status="selectable",
                )
            )

        app = FastAPI()
        app.include_router(scheduled_agents, prefix="/api")
        app.add_exception_handler(DomainError, domain_error_handler)
        path = "/api/scheduled-tasks"
        fields = {
            "request_id": "auto-project-plan",
            "agent_slug": "plan-agent",
            "name": "核对库存",
            "prompt": "检查库存",
            "model_spec": "fixture:chat",
            "cron_expression": "30 9 * * *",
            "timezone": "UTC",
            "target": target,
        }
        async with serve_http(app) as client:
            rejected = await client.post(path, headers=headers, json={**fields, "project_id": "foreign-project"})
            assert rejected.status_code == 404
            if target == "new":
                now = datetime(2030, 6, 1, tzinfo=UTC)
                with monkeypatch.context() as clock:
                    clock.setattr(scheduled_tasks, "utc_now", lambda: now)
                    once = {**fields, "request_id": "once-replay", "cron_expression": None, "at": "2030-06-01T00:01:00Z"}
                    first = await client.post(path, headers=headers, json=once)
                    assert first.status_code == 200, first.text
                    now += timedelta(minutes=2)
                    replay = await client.post(path, headers=headers, json=once)
                    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
                    expired = await client.post(path, headers=headers, json={**once, "request_id": "never-created"})
                    assert expired.status_code == 422
                    assert expired.json()["detail"]["code"] == "schedule_create_time_elapsed"
            created = await client.post(path, headers=headers, json=fields)
            assert created.status_code == 200, created.text
            job = created.json()
            assert job["project_id"] is None
            async with sessions() as db:
                assert await db.scalar(select(Project.id).where(Project.uid == owner.uid)) is None

            workdirs = []
            for request_id in ("auto-run-1", "auto-run-2"):
                response = await client.post(f"{path}/{job['id']}/run-now", headers=headers, json={"request_id": request_id})
                assert response.status_code == 200, response.text
                run = response.json()
                assert run["input_id"] and run["thread_id"], run
                async with sessions.begin() as db:
                    occurrence = await db.get(ScheduledAgentRun, run["id"])
                    assert occurrence.project_id is None and occurrence.status == "submitted"
                    thread = await db.scalar(select(Session).where(Session.thread_id == run["thread_id"]))
                    project = await db.get(Project, thread.project_id)
                    assert project.uid == owner.uid and project.selection_status == "implicit"
                    assert (user_workspace_dir(owner.uid) / project.workdir_path).is_dir()
                    workdirs.append(project.workdir_path)
                    item = await db.get(AgentInput, run["input_id"])
                    assert (item.thread_id, item.external_id) == (thread.thread_id, occurrence.id)
                    await AgentInputRepository(db).cancel(item)

            assert len(set(workdirs)) == (1 if target == "new_once" else 2)
            if target == "new_once":
                async with sessions.begin() as db:
                    stored = await db.get(ScheduledAgentJob, job["id"])
                    before = stored.reuse_thread_id
                    thread = await db.scalar(select(Session).where(Session.thread_id == before))
                    thread.status = "archived"
                    repo = ScheduledAgentRepository(db)
                    due = utc_now()
                    batch = [
                        (
                            await scheduled_tasks._create_run_record(
                                repo=repo,
                                job=stored,
                                trigger="script",
                                occurrence_key=f"script:test:{index}",
                                scheduled_for=due + timedelta(seconds=index),
                            )
                        ).id
                        for index in range(1)
                    ]
                    if rebind:
                        stored.reuse_thread_id = "new-configuration-thread"
                for run_id in batch:
                    result = await scheduled_tasks.dispatch_scheduled_run(scheduled_run_id=run_id)
                    assert result["thread_id"] != before and result["input_id"], result
                    async with sessions.begin() as db:
                        await AgentInputRepository(db).cancel(await db.get(AgentInput, result["input_id"]))
                async with sessions() as db:
                    stored = await db.get(ScheduledAgentJob, job["id"])
                    records = (await db.scalars(select(ScheduledAgentRun).where(ScheduledAgentRun.id.in_(batch)))).all()
                    [replacement] = {record.thread_id for record in records}
                    assert stored.reuse_thread_id == ("new-configuration-thread" if rebind else replacement)
                    for record in records:
                        assert (await db.get(AgentInput, record.input_id)).thread_id == replacement
