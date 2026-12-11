"""真实模型协议、worker 和个人任务定义的端到端测试。"""

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from test.e2e.e2e_helpers import (
    archive_public_thread,
    create_lifecycle_agent,
    delete_agent,
    postgres_dsn,
    register_replay_provider,
    wait_for_consumed_input,
    wait_for_terminal_turn,
)
from test.e2e.test_container_agent_execution_e2e import decide_approval, wait_for_action
from test.live_api_cleanup import make_test_session_title
from test.support.openai_replay_server import send_openai_sse_response, serve_replay_handler
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.services.memory_history import MemoryHistoryService
from yuxi.modules.schedules.repository import ScheduledAgentRepository

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.slow, pytest.mark.self_managed_resources, pytest.mark.timeout(180)]


def _send_schedule_response(handler, model, name, args, call_id, reply="结束"):
    """按指定工具选择或文本回复重放模型协议。"""
    delta, finish = {"role": "assistant", "content": reply}, "stop"
    if name:
        call = {
            "index": 0,
            "type": "function",
            "id": call_id,
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        delta, finish = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
    common = {"id": "schedule-replay", "object": "chat.completion.chunk", "model": model}
    send_openai_sse_response(
        handler,
        [
            {**common, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        ],
    )


async def test_worker_manages_scheduled_task(e2e_client, e2e_headers):
    """批准新计划后取得创建回执，验证暂停、局部更新、恢复和软删除。"""
    client, headers = e2e_client, e2e_headers
    uid = (await client.get("/api/auth/me", headers=headers)).json()["uid"]
    provider = f"schedule-replay-{uuid.uuid4().hex[:8]}"
    task_names = [
        "upsert_scheduled_task",
        "pause_scheduled_task",
        "delete_scheduled_task",
        "list_recent_scheduled_runs",
        "list_scheduled_tasks",
    ]
    receipts = []

    class Handler(BaseHTTPRequestHandler):
        """只重放模型选择；目标 ID 必须来自真实工具返回。"""

        def do_POST(self):
            """从工具消息选择下一个动作。"""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            results = [item for item in body["messages"] if item["role"] == "tool"]
            offered = {t["function"]["name"] for t in body.get("tools", [])}
            assert "run_scheduled_task_now" not in offered
            if not results:
                assert "load_plugin" in offered and offered.isdisjoint(task_names)
                name, args = "load_plugin", {"plugin_id": "scheduled-tasks"}
            else:
                assert set(task_names) <= offered
                if len(results) == 1:
                    assert "list_scheduled_tasks" in str(results[0]["content"])
                elif results[-1]["tool_call_id"] == "schedule-7":
                    receipts.append(results[-1]["content"])
                else:
                    receipts.append(json.loads(results[-1]["content"]))
                target = {"job_id": receipts[0]["job_id"]} if receipts else {}
                actions = [
                    (
                        "upsert_scheduled_task",
                        {"name": "年度检查", "prompt": "检查", "cron_expression": "0 9 1 1 *", "timezone": "Asia/Shanghai"},
                    ),
                    ("pause_scheduled_task", target),
                    ("upsert_scheduled_task", {**target, "prompt": "更新后的检查"}),
                    ("upsert_scheduled_task", {**target, "resume": True}),
                    ("list_recent_scheduled_runs", target),
                    ("delete_scheduled_task", target),
                    ("pause_scheduled_task", target),
                ]
                name, args = actions[len(receipts)] if len(receipts) < len(actions) else (None, {})
            _send_schedule_response(self, body["model"], name, args, f"schedule-{len(results)}")

    slug = thread_id = turn_id = None
    with serve_replay_handler(Handler) as url:
        await register_replay_provider(client, headers, base_url=url, provider_id=provider)
        try:
            slug = await create_lifecycle_agent(
                client, headers, uid, plugins=["scheduled-tasks"], model_spec=f"{provider}:deterministic-chat"
            )
            response = await client.post(
                "/api/v1/agents/sessions",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                json={
                    "agent_id": slug,
                    "input": "管理年度检查任务",
                    "title": make_test_session_title("schedule-tools"),
                    "tool_approval_mode": "default",
                },
            )
            assert response.status_code == 201, response.text
            thread_id = response.json()["id"]
            consumed = await wait_for_consumed_input(client, headers, response.json()["yuxi"]["receipt"])
            turn_id = consumed["turn_id"]
            await _approve_schedule_creation(client, headers, consumed, uid=uid, agent_slug=slug)
            turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=90)
            assert turn["status"] == "completed", turn
            assert [item["enabled"] for item in receipts[:4]] == [True, False, False, True]
            job_id = receipts[0]["job_id"]
            assert receipts[4] == {"runs": []}
            assert receipts[5] == {"job_id": job_id, "deleted": True}
            assert "找不到该定时任务" in receipts[6]
            conn = await asyncpg.connect(postgres_dsn())
            try:
                row = await conn.fetchrow(
                    "SELECT j.*, s.project_id AS caller_project FROM scheduled_agent_jobs j "
                    "JOIN sessions s ON s.thread_id=$2 WHERE j.id=$1",
                    job_id,
                    thread_id,
                )
                assert (row["uid"], row["project_id"], row["agent_slug"]) == (uid, row["caller_project"], slug)
                assert (row["name"], row["prompt"], row["timezone"], row["tool_approval_mode"]) == (
                    "年度检查",
                    "更新后的检查",
                    "Asia/Shanghai",
                    "default",
                )
                assert not row["enabled"] and row["deleted_at"] is not None
            finally:
                await conn.close()
        finally:
            if thread_id:
                await archive_public_thread(client, headers, thread_id, turn_id=turn_id)
            if slug:
                for job in (await client.get("/api/scheduled-tasks", headers=headers)).json()["jobs"]:
                    if job["agent_slug"] == slug:
                        await client.delete(f"/api/scheduled-tasks/{job['id']}", headers=headers)
                await delete_agent(client, headers, slug)
            await client.delete(f"/api/system/model-providers/{provider}", headers=headers)


async def test_each_execution_location_preserves_occurrence_results(e2e_client, e2e_headers, openai_replay_url):
    """同一任务先独立执行两次，再复用两次，每次均归属独立结果。"""
    client, headers = e2e_client, e2e_headers
    uid = (await client.get("/api/auth/me", headers=headers)).json()["uid"]
    provider = f"schedule-reuse-{uuid.uuid4().hex[:8]}"
    await register_replay_provider(client, headers, provider_id=provider, base_url=openai_replay_url)
    slug = project_id = job_id = None
    directory = f"schedule-{uuid.uuid4().hex}"
    turns = {}
    anchors = {}
    load_models()
    engine = create_async_engine(os.environ["POSTGRES_URL"])
    conn = await asyncpg.connect(postgres_dsn())
    try:
        slug = await create_lifecycle_agent(client, headers, uid, model_spec=f"{provider}:deterministic-chat")
        created = await client.post("/api/workspace/directory", headers=headers, json={"parent_path": "/", "name": directory})
        assert created.status_code == 200, created.text
        project = await client.post(
            "/api/projects",
            headers=headers,
            json={"name": "执行位置", "request_id": str(uuid.uuid4()), "workdir": {"mode": "linked", "path": directory}},
        )
        assert project.status_code == 200, project.text
        project_id = project.json()["id"]
        job = await client.post(
            "/api/scheduled-tasks",
            headers=headers,
            json={
                "request_id": str(uuid.uuid4()),
                "name": make_test_session_title("schedule-location"),
                "prompt": "汇报执行结果",
                "project_id": project_id,
                "agent_slug": slug,
                "cron_expression": "0 9 1 1 *",
                "timezone": "UTC",
            },
        )
        assert job.status_code == 200, job.text
        assert job.json()["target"] == "new"
        job_id = job.json()["id"]
        path = f"/api/scheduled-tasks/{job_id}"
        inputs, results, threads = set(), set(), []
        for index in range(5):
            if index == 2:
                update = await client.patch(path, headers=headers, json={"target": "new_once"})
                assert update.json()["target"] == "new_once"
            if index == 4:
                # 归档会撤回记忆读取权限，先核对同一会话的两个独立结果锚点。
                async with AsyncSession(engine) as db:
                    session = await db.scalar(select(Session).where(Session.thread_id == threads[-1]))
                    recent = await ScheduledAgentRepository(db).recent_run_summaries(uid, session, job_id, 2)
                    assert {row["message_id"] for row in recent} == {anchor[2] for anchor in anchors.values() if anchor[0] == threads[-1]}
                    for row in recent:
                        reply = await MemoryHistoryService(db).read_memory_messages(
                            uid=uid, thread_id=row["thread_id"], message_id=row["message_id"], limit=1
                        )
                        [message] = reply["messages"]
                        assert message["message_id"] == row["message_id"] and message["content"]
                await archive_public_thread(client, headers, threads[-1], turn_id=turns.pop(threads[-1]))
            intent = {"request_id": str(uuid.uuid4())}
            triggered = await client.post(f"{path}/run-now", headers=headers, json=intent)
            assert triggered.status_code == 200, triggered.text
            occurrence = triggered.json()
            assert occurrence["input_id"], occurrence
            thread = occurrence["thread_id"]
            consumed = await wait_for_consumed_input(
                client,
                headers,
                {
                    "session_id": thread,
                    "input_id": occurrence["input_id"],
                    "turn_id": None,
                    "run_id": None,
                },
            )
            turn = consumed["turn_id"]
            turns[thread] = turn
            terminal = await wait_for_terminal_turn(client, headers, thread, turn)
            assert terminal["status"] == "completed", terminal
            message_id = await conn.fetchval(
                "SELECT r.output_message_id FROM agent_turns t JOIN agent_runs r ON r.id=t.result_run_id WHERE t.id=$1", turn
            )
            assert message_id is not None and message_id not in results
            replay = (await client.post(f"{path}/run-now", headers=headers, json=intent)).json()
            assert (replay["id"], replay["turn_id"]) == (occurrence["id"], turn)
            inputs.add(occurrence["input_id"])
            results.add(message_id)
            anchors[occurrence["id"]] = (thread, turn, message_id)
            threads.append(thread)
        assert len(inputs) == len(results) == 5
        assert len(set(threads[:3])) == 3 and threads[2] == threads[3]
        assert threads[4] not in threads[:4]
        assert await conn.fetchval("SELECT reuse_thread_id FROM scheduled_agent_jobs WHERE id=$1", job_id) == threads[4]
        history = (await client.get(f"{path}/runs", headers=headers)).json()
        assert history["total"] == 5 and len({r["turn_id"] for r in history["items"]}) == 5
        async with AsyncSession(engine) as db:
            session = await db.scalar(select(Session).where(Session.thread_id == threads[-1]))
            summaries = await ScheduledAgentRepository(db).recent_run_summaries(uid, session, job_id, 5)
            assert {r["occurrence_id"]: (r["thread_id"], r["turn_id"], r["message_id"]) for r in summaries} == anchors

        # 保留真实 Input、Receipt、Turn 与结果，只重现进程中断时尚未回填的调度记录。
        removed = await client.delete(path, headers=headers)
        assert removed.status_code == 200
        await conn.execute(
            "UPDATE scheduled_agent_runs SET input_id=NULL, status='dispatching', created_at=now()-interval '2 minutes' WHERE id=$1",
            occurrence["id"],
        )
        async with asyncio.timeout(60):
            while True:
                recovered = await conn.fetchrow("SELECT status,input_id FROM scheduled_agent_runs WHERE id=$1", occurrence["id"])
                if recovered["status"] != "dispatching":
                    break
                await asyncio.sleep(0.25)
        assert tuple(recovered) == ("submitted", occurrence["input_id"])
        assert await conn.fetchval("SELECT count(*) FROM agent_inputs WHERE external_id=$1 AND uid=$2", occurrence["id"], uid) == 1

    finally:
        await conn.close()
        await engine.dispose()
        if job_id:
            await client.delete(f"/api/scheduled-tasks/{job_id}", headers=headers)
        for thread, turn in turns.items():
            await archive_public_thread(client, headers, thread, turn_id=turn)
        if project_id:
            await client.delete(f"/api/projects/{project_id}", headers=headers)
        await client.delete("/api/workspace/file", headers=headers, params={"path": directory})
        if slug:
            await delete_agent(client, headers, slug)
        await client.delete(f"/api/system/model-providers/{provider}", headers=headers)


async def test_fresh_session_finds_paused_task_before_page_runs_it(e2e_client, e2e_headers):
    """新会话只查找任务，页面的立即运行保留暂停状态并产生结果。"""
    client, headers = e2e_client, e2e_headers
    uid = (await client.get("/api/auth/me", headers=headers)).json()["uid"]
    provider = f"schedule-manual-{uuid.uuid4().hex[:8]}"
    found = {}

    class Handler(BaseHTTPRequestHandler):
        """管理会话从工具结果取 ID，任务会话只产出结果消息。"""

        def do_POST(self):
            """根据当前请求中的用户指令及工具消息返回下一步。"""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            last_user = next(m for m in reversed(body["messages"]) if m["role"] == "user")
            results = [m for m in body["messages"] if m["role"] == "tool"]
            name, args, reply = None, {}, "结束"
            if "执行暂停任务" in str(last_user["content"]):
                reply = "暂停任务试跑完成"
            elif not results:
                name, args = "load_plugin", {"plugin_id": "scheduled-tasks"}
            elif len(results) == 1:
                name = "list_scheduled_tasks"
            else:
                [task] = json.loads(results[-1]["content"])["tasks"]
                assert task["enabled"] is False and task["next_run_at"] is None and "prompt" not in task
                found.update(task)
            _send_schedule_response(self, body["model"], name, args, f"manual-{len(results)}", reply)

    slug = job_id = None
    threads = {}
    conn = await asyncpg.connect(postgres_dsn())
    with serve_replay_handler(Handler) as url:
        await register_replay_provider(client, headers, base_url=url, provider_id=provider)
        try:
            slug = await create_lifecycle_agent(
                client, headers, uid, plugins=["scheduled-tasks"], model_spec=f"{provider}:deterministic-chat"
            )
            original = await client.post(
                "/api/v1/agents/sessions",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                json={"agent_id": slug, "title": make_test_session_title("schedule-original")},
            )
            original.raise_for_status()
            threads[original.json()["id"]] = None
            project = original.json()["yuxi"]["project_id"]
            job = await client.post(
                "/api/scheduled-tasks",
                headers=headers,
                json={
                    "request_id": str(uuid.uuid4()),
                    "project_id": project,
                    "agent_slug": slug,
                    "enabled": False,
                    "name": "暂停的检查",
                    "cron_expression": "0 9 1 1 *",
                    "timezone": "UTC",
                    "prompt": "执行暂停任务",
                },
            )
            job.raise_for_status()
            job_id = job.json()["id"]
            assert (await client.get(f"/api/scheduled-tasks/{job_id}/runs", headers=headers)).json()["total"] == 0
            fresh = await client.post(
                "/api/v1/agents/sessions",
                headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
                json={
                    "agent_id": slug,
                    "project_id": project,
                    "input": "查找暂停的检查任务",
                    "title": make_test_session_title("schedule-lookup"),
                },
            )
            fresh.raise_for_status()
            thread = fresh.json()["id"]
            assert thread not in threads
            threads[thread] = None
            turn = await wait_for_consumed_input(client, headers, fresh.json()["yuxi"]["receipt"])
            threads[thread] = turn["turn_id"]
            assert (await wait_for_terminal_turn(client, headers, thread, turn["turn_id"]))["status"] == "completed"
            assert found["job_id"] == job_id
            assert (await client.get(f"/api/scheduled-tasks/{job_id}/runs", headers=headers)).json()["total"] == 0
            triggered = await client.post(f"/api/scheduled-tasks/{job_id}/run-now", headers=headers, json={"request_id": str(uuid.uuid4())})
            triggered.raise_for_status()
            history = (await client.get(f"/api/scheduled-tasks/{job_id}/runs", headers=headers)).json()
            assert history["total"] == 1
            [run] = history["items"]
            assert (run["id"], run["trigger"]) == (triggered.json()["id"], "manual")
            target = run["thread_id"]
            threads[target] = None
            consumed = await wait_for_consumed_input(
                client, headers, {"session_id": target, "input_id": run["input_id"], "turn_id": None, "run_id": None}
            )
            threads[target] = consumed["turn_id"]
            assert (await wait_for_terminal_turn(client, headers, target, consumed["turn_id"]))["status"] == "completed"
            assert (
                await conn.fetchval(
                    "SELECT m.content FROM agent_turns t JOIN agent_runs r ON r.id=t.result_run_id "
                    "JOIN messages m ON m.id=r.output_message_id WHERE t.id=$1",
                    consumed["turn_id"],
                )
                == "暂停任务试跑完成"
            )
            row = await conn.fetchrow("SELECT enabled, next_run_at FROM scheduled_agent_jobs WHERE id=$1", job_id)
            assert not row["enabled"]
            assert row["next_run_at"].isoformat() == job.json()["next_run_at"].replace("Z", "+00:00")
        finally:
            await conn.close()
            if job_id:
                await client.delete(f"/api/scheduled-tasks/{job_id}", headers=headers)
            for thread, turn_id in threads.items():
                await archive_public_thread(client, headers, thread, turn_id=turn_id)
            if slug:
                await delete_agent(client, headers, slug)
            await client.delete(f"/api/system/model-providers/{provider}", headers=headers)


async def test_once_fires_in_creation_thread_after_another_thread_renames_it(e2e_client, e2e_headers):
    """A 的一次性任务由 B 改名，真实到期后只有 A 接收一次后台输入。"""
    client, headers = e2e_client, e2e_headers
    uid = (await client.get("/api/auth/me", headers=headers)).json()["uid"]
    provider = f"schedule-once-{uuid.uuid4().hex[:8]}"
    receipts = {}
    instruction = "核对预约库存"
    expected_reply = "已完成本次库存核对"

    class Handler(BaseHTTPRequestHandler):
        """从当前会话的可见工具结果取得任务身份，收到定时输入时返回验收正文。"""

        def do_POST(self):
            """区分创建会话、编辑会话和到期后的新 Turn。"""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = body["messages"]
            # 会话状态通知也使用 user role；选中本次测试真实提交的工作输入。
            markers = ("创建预约", "查找预约并改名", instruction)
            latest = next(
                i
                for i in reversed(range(len(messages)))
                if messages[i]["role"] == "user" and any(marker in str(messages[i]["content"]) for marker in markers)
            )
            user_text = str(messages[latest]["content"])
            results = [m for m in messages[latest + 1 :] if m["role"] == "tool"]
            name, args, reply = None, {}, "管理完成"
            if instruction in user_text:
                reply = expected_reply
            elif not results:
                name, args = "load_plugin", {"plugin_id": "scheduled-tasks"}
            elif "创建预约" in user_text:
                if len(results) == 1:
                    due = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=45)
                    name, args = (
                        "upsert_scheduled_task",
                        {
                            "job_id": None,
                            "name": "预约检查",
                            "prompt": instruction,
                            "at": due.isoformat(),
                            "timezone": "Asia/Shanghai",
                            "target": "this_session",
                        },
                    )
                else:
                    receipts["created"] = json.loads(results[-1]["content"])
            elif len(results) == 1:
                name = "list_scheduled_tasks"
            elif len(results) == 2:
                [task] = json.loads(results[-1]["content"])["tasks"]
                name, args = "upsert_scheduled_task", {"job_id": task["job_id"], "name": "改名后的预约"}
            else:
                receipts["edited"] = json.loads(results[-1]["content"])
            _send_schedule_response(self, body["model"], name, args, f"once-{len(results)}", reply)

    slug = None
    threads = {}
    conn = await asyncpg.connect(postgres_dsn())

    async def chat(label, *, project=None, approve_creation=False):
        """新建独立的真实会话并等它完成本轮工具管理。"""
        response = await client.post(
            "/api/v1/agents/sessions",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "agent_id": slug,
                "input": label,
                "title": make_test_session_title("once"),
                "tool_approval_mode": "default",
                **({"project_id": project} if project else {}),
            },
        )
        response.raise_for_status()
        session = response.json()
        thread = session["id"]
        threads[thread] = None
        turn = await wait_for_consumed_input(client, headers, session["yuxi"]["receipt"])
        threads[thread] = turn["turn_id"]
        if approve_creation:
            await _approve_schedule_creation(client, headers, turn, uid=uid, agent_slug=slug)
        assert (await wait_for_terminal_turn(client, headers, thread, turn["turn_id"]))["status"] == "completed"
        return thread, session["yuxi"]["project_id"]

    with serve_replay_handler(Handler) as url:
        await register_replay_provider(client, headers, base_url=url, provider_id=provider)
        try:
            slug = await create_lifecycle_agent(
                client, headers, uid, plugins=["scheduled-tasks"], model_spec=f"{provider}:deterministic-chat"
            )
            a, project = await chat("创建预约", approve_creation=True)
            b, _ = await chat("查找预约并改名", project=project)
            assert a != b
            created, edited = receipts["created"], receipts["edited"]
            job_id = created["job_id"]
            assert (edited["job_id"], edited["name"]) == (job_id, "改名后的预约")
            for receipt in (created, edited):
                assert receipt["target"] == "this_session" and receipt["target_thread_id"] == a
                local = datetime.fromisoformat(receipt["next_run_at_local"])
                assert local.utcoffset() == timedelta(hours=8) and local == datetime.fromisoformat(created["at"])
            assert await conn.fetchval("SELECT now() < next_run_at FROM scheduled_agent_jobs WHERE id=$1", job_id)
            async with asyncio.timeout(105):
                while True:
                    response = await client.get(f"/api/scheduled-tasks/{job_id}/runs", headers=headers)
                    response.raise_for_status()
                    history = response.json()
                    if history["items"] and history["items"][0]["status"] == "completed":
                        break
                    await asyncio.sleep(0.5)
            assert history["total"] == 1
            [run] = history["items"]
            assert (run["trigger"], run["thread_id"]) == ("scheduled", a)
            threads[a] = run["turn_id"]
            [row] = await conn.fetch(
                "SELECT i.thread_id,i.kind,i.source,i.channel,i.origin_metadata,m.content AS output,"
                " user_message.content AS instruction FROM agent_inputs i "
                " JOIN agent_input_receipts rec ON rec.input_id=i.id AND rec.idempotency_key=i.external_id "
                " JOIN agent_turns t ON t.id=i.turn_id JOIN agent_runs r ON r.id=t.result_run_id "
                " JOIN messages m ON m.id=r.output_message_id JOIN messages user_message ON user_message.source_input_id=i.id "
                " WHERE i.external_id=$1 AND i.uid=$2",
                run["id"],
                uid,
            )
            assert (row["thread_id"], row["kind"], row["source"], row["channel"], row["output"]) == (
                a,
                "follow_up",
                "scheduled_agent",
                "worker",
                expected_reply,
            )
            meta = json.loads(row["origin_metadata"])
            assert (meta["scheduled_job_id"], meta["scheduled_run_id"], meta["trigger"]) == (job_id, run["id"], "scheduled")
            assert instruction in row["instruction"] and row["instruction"] != instruction
            assert await conn.fetchval("SELECT count(*) FROM agent_inputs WHERE external_id=$1", run["id"]) == 1
            jobs = (await client.get("/api/scheduled-tasks", headers=headers)).json()["jobs"]
            [ended] = [j for j in jobs if j["id"] == job_id]
            assert (ended["status"], ended["next_run_at"], ended["target_thread_id"]) == ("ended", None, a)
        finally:
            await conn.close()
            if slug:
                for job in (await client.get("/api/scheduled-tasks", headers=headers)).json()["jobs"]:
                    if job["agent_slug"] == slug:
                        await client.delete(f"/api/scheduled-tasks/{job['id']}", headers=headers)
            for thread, turn_id in threads.items():
                await archive_public_thread(client, headers, thread, turn_id=turn_id)
            if slug:
                await delete_agent(client, headers, slug)
            await client.delete(f"/api/system/model-providers/{provider}", headers=headers)


async def _approve_schedule_creation(client, headers, consumed, *, uid, agent_slug):
    """核对真实审批等待点和未写入的计划，再提交批准事件。"""
    thread_id, turn_id = consumed["session_id"], consumed["turn_id"]
    waitpoint = await wait_for_action(client, headers, thread_id, turn_id)
    assert (waitpoint["kind"], waitpoint["run_id"]) == ("approval", consumed["run_id"])
    [call] = waitpoint["calls"]
    assert call["name"] == "upsert_scheduled_task" and call["args"].get("job_id") is None
    conn = await asyncpg.connect(postgres_dsn())
    try:
        count = await conn.fetchval("SELECT count(*) FROM scheduled_agent_jobs WHERE uid=$1 AND agent_slug=$2", uid, agent_slug)
        assert count == 0, "批准前不应写入计划"
    finally:
        await conn.close()
    await decide_approval(client, headers, thread_id, turn_id, waitpoint, ["approve"])
