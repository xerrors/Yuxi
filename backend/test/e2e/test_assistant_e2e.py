"""Assistant经过真实 API、worker、消息持久化和文件系统的验收。"""

import asyncio
import base64
import json
import uuid
from contextlib import AsyncExitStack

import asyncpg
import httpx
import pytest
import pytest_asyncio

from test.e2e.e2e_helpers import (
    delete_test_resource,
    public_message,
    register_replay_provider,
    wait_for_consumed_input,
    wait_for_terminal_turn,
)
from test.support.assistant_replay_server import COOP_INTERNAL_NOTE, AssistantReplayHandler
from test.support.openai_replay_server import serve_replay_handler
from test.support.postgres import postgres_dsn
from test.support.public_events import read_events
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.extensions.triggers.github_inbox import poll
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import shanghai_now, utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.slow, pytest.mark.self_managed_resources]
ASSISTANT_SESSIONS = "/api/v1/agents/me/assistant/sessions"


async def _new_assistant_user(client, e2e_headers, cleanup, suffix, *, admin=False):
    """创建有独立登录身份的临时用户，测试结束删除。"""
    departments = (await client.get("/api/departments", headers=e2e_headers)).json()
    created = await client.post(
        "/api/auth/users",
        headers=e2e_headers,
        json={
            "username": "pytest_pa_" + suffix,
            "password": "TestPersonal123!",
            "department_id": departments[0]["id"],
            "role": "superadmin" if admin else "user",
        },
    )
    assert created.status_code == 200, created.text
    user = created.json()
    cleanup.push_async_callback(delete_test_resource, client, e2e_headers, f"/api/auth/users/{user['id']}")
    token = await client.post("/api/auth/token", data={"username": user["uid"], "password": "TestPersonal123!"})
    assert token.status_code == 200, token.text
    headers = {"Authorization": "Bearer " + token.json()["access_token"]}
    return user, headers


@pytest_asyncio.fixture
async def assistant_runtime(e2e_client, e2e_headers, request):
    """在新用户下创建唯一助理，所有执行仍使用真实 worker。"""
    client = e2e_client
    suffix = uuid.uuid4().hex[:8]
    provider = "assistant-" + suffix
    previous = (await client.get("/api/system/config", headers=e2e_headers)).json()
    original_models = {key: previous[key] for key in ("assistant_model", "default_model")}
    mode = getattr(request, "param", None)
    public_schedule = mode == "public-key-schedule"
    ordinary_provider = provider + "-ordinary" if public_schedule else provider
    async with AsyncExitStack() as cleanup:
        replay = cleanup.enter_context(serve_replay_handler(AssistantReplayHandler))
        await register_replay_provider(client, e2e_headers, provider_id=provider, base_url=replay, cleanup=cleanup)
        if public_schedule:
            await register_replay_provider(client, e2e_headers, provider_id=ordinary_provider, base_url=replay, cleanup=cleanup)
        model = provider + ":deterministic-chat"
        ordinary_model = ordinary_provider + ":deterministic-chat"
        cleanup.push_async_callback(_set_options, client, e2e_headers, original_models)
        await _set_options(client, e2e_headers, {"assistant_model": model, "default_model": ordinary_model})
        user, headers = await _new_assistant_user(client, e2e_headers, cleanup, suffix, admin=mode == "inbox")
        conversation_headers = headers
        if mode in {"public-key", "public-key-schedule"}:
            issued = await client.post(
                "/api/user/apikey/", headers=headers, json={"request_id": str(uuid.uuid4()), "name": "本人", "access_level": "agents"}
            )
            assert issued.status_code == 200, issued.text
            conversation_headers = {"Authorization": "Bearer " + issued.json()["secret"]}
            discovery = "/api/v1/agents/me/assistant"
            absent = await client.get(discovery, headers=conversation_headers)
            assert absent.status_code == 200 and absent.json()["assistant"] is None
            first = await client.put(discovery, headers=conversation_headers)
            assert first.status_code == 200, first.text
        else:
            first = await client.post("/api/assistant", headers=headers, json={"name": "测试助理", "avatar": "/icons/assistant/orbit.svg"})
            assert first.status_code == 200, first.text
        result = first.json()
        db = await asyncpg.connect(postgres_dsn())
        cleanup.push_async_callback(db.close)
        yield {
            "client": client,
            "headers": conversation_headers,
            "web_headers": headers,
            "admin": e2e_headers,
            "user": user,
            "assistant": result["assistant"],
            "db": db,
            "model": model,
            "ordinary_model": ordinary_model,
        }


async def _set_options(client, headers, updates):
    """通过同一系统设置接口应用或恢复用例配置。"""
    response = await client.post("/api/system/config/update", headers=headers, json=updates)
    assert response.status_code == 200, response.text


async def submit(runtime, text, *, following_messages=(), attachment_file_ids=(), headers=None):
    """提交文字并回读其实际消费到的 Input/Turn。"""
    thread = runtime["assistant"]["thread_id"]
    headers = headers or runtime["headers"]
    response = await runtime["client"].post(
        f"{ASSISTANT_SESSIONS}/{thread}/events",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        json={
            "events": [
                {
                    "type": "agent.session.input.message",
                    "input": [public_message(text), *[public_message(message) for message in following_messages]],
                    "yuxi": {
                        "mode": "steer",
                        "attachment_file_ids": list(attachment_file_ids),
                    },
                }
            ]
        },
    )
    assert response.status_code == 202, response.text
    accepted = await wait_for_consumed_input(runtime["client"], headers, response.json(), session_prefix=ASSISTANT_SESSIONS)
    terminal = await wait_for_terminal_turn(
        runtime["client"], headers, thread, accepted["turn_id"], timeout=60, session_prefix=ASSISTANT_SESSIONS
    )
    assert terminal["status"] == "completed", terminal
    return accepted


async def _get(runtime, path, **params):
    """用该用户的访问身份读取真实接口，拒绝路径由用例单独核对。"""
    response = await runtime["client"].get(path, headers=runtime["headers"], params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def _conversation(runtime):
    thread = runtime["assistant"]["thread_id"]
    return (await _get(runtime, f"{ASSISTANT_SESSIONS}/{thread}/conversation", order="asc"))["data"]


async def _items(runtime):
    thread = runtime["assistant"]["thread_id"]
    return (await _get(runtime, f"/api/v1/agents/sessions/{thread}/items", order="asc", limit=100))["data"]


async def _turn_events(runtime, turn_id):
    """从真实订阅截取本轮结束前的事件，连接提前关闭必须报错。"""
    path = f"/api/v1/agents/sessions/{runtime['assistant']['thread_id']}/events"
    events = []
    async with asyncio.timeout(20), runtime["client"].stream("GET", path, headers=runtime["headers"]) as stream:
        assert stream.status_code == 200
        async for _, event in read_events(stream):
            if event.get("turn_id") == turn_id:
                if event["type"] == "agent.session.turn.completed":
                    return events
                events.append(event)
    pytest.fail(f"订阅提前结束，未读到本轮完成事件 {turn_id}")


async def _tools(runtime, receipt):
    """按持久顺序核对真实执行次数，模型声明不计入工具调用。"""
    calls = await runtime["db"].fetch(
        "SELECT extra_metadata->>'tool_name' AS name FROM messages WHERE turn_id=$1 AND role='tool' ORDER BY sequence",
        receipt["turn_id"],
    )
    return [row["name"] for row in calls]


async def test_assistant_reads_only_requested_file_and_reports_damaged_notes(assistant_runtime):
    """坏记忆不影响直接问答。网页按需查文件再回复，原件保持不变且不会外发。"""
    r = assistant_runtime
    workspace = user_workspace_dir(r["user"]["uid"]) / "agents/assistant"
    memory = workspace / "MEMORY.md"
    original = b"PRIVATE_BAD_MEMORY\xff"
    memory.write_bytes(original)
    marker = "PROOF-" + uuid.uuid4().hex
    (workspace / "memory" / "proof.md").write_text(marker)
    direct = await submit(r, "ASSISTANT_SEND 只答这条消息")
    assert await _tools(r, direct) == ["send"]
    for request in ("ASSISTANT_FILE_PROBE 正文是什么", "ASSISTANT_FILE_PROBE_BAD 能读我的记忆吗"):
        assert await _tools(r, await submit(r, request)) == ["read_file", "send"]
    items = await _conversation(r)
    assert [item["role"] for item in items] == ["user", "assistant"] * 3
    assert [item["content"][0]["text"] for item in items[1::2]] == [
        "这是通过 send 发出的消息。",
        marker,
        "记忆文件无法按 UTF-8 读取，原文件已保留。",
    ]
    assert all(item.get("delivery") is None for item in items)
    assert not await r["db"].fetchval(
        "SELECT count(*) FROM channel_replies q JOIN messages m ON m.id=q.delivery_message_id WHERE m.turn_id=$1",
        direct["turn_id"],
    )
    assert memory.read_bytes() == original


async def test_assistant_settings_apply_to_next_run_in_same_main_session(assistant_runtime):
    """保存设置后回读同一主对话前后两次真实 worker 执行的清单。"""

    class SettingsReplayHandler(AssistantReplayHandler):
        """新模型只有在插件激活并开放定时工具后才交付验证标记。"""

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["content-length"])))
            messages = request["messages"]
            tools = {tool["function"]["name"] for tool in request["tools"]}
            last_user = next(message for message in reversed(messages) if message["role"] == "user")
            assert "修改设置后" in str(last_user["content"])
            results = {message.get("tool_call_id"): message["content"] for message in messages if message["role"] == "tool"}
            if "settings-plugin" not in results:
                assert "load_plugin" in tools and "list_scheduled_tasks" not in tools
                self.write_tool("settings-plugin", "load_plugin", {"plugin_id": "scheduled-tasks"})
            elif "settings-delivery" not in results:
                assert "list_scheduled_tasks" in tools
                self.write_tool("settings-delivery", "send", {"content": "ASSISTANT_SETTINGS_PLUGIN_ACTIVE"})
            else:
                self.write_completion([], content="ASSISTANT_SETTINGS_VERIFIED")

    runtime = assistant_runtime
    client, headers, db = runtime["client"], runtime["web_headers"], runtime["db"]
    thread_id = runtime["assistant"]["thread_id"]
    async with AsyncExitStack() as cleanup:
        replay = cleanup.enter_context(serve_replay_handler(SettingsReplayHandler))
        provider = "assistant-settings-" + uuid.uuid4().hex[:8]
        await register_replay_provider(client, runtime["admin"], provider_id=provider, base_url=replay, cleanup=cleanup)
        new_model = provider + ":deterministic-chat"

        settings = await client.get("/api/assistant/settings", headers=headers)
        assert settings.status_code == 200, settings.text
        assert settings.json()["context"]["skills"] == "all"
        plugins = settings.json()["configurable_items"]["plugins"]
        assert "scheduled-tasks" in {option["key"] for option in plugins["options"]}

        initial = await client.patch("/api/assistant", headers=headers, json={"config_json": {"context": {"plugins": []}}})
        assert initial.status_code == 200, initial.text
        before = await submit(runtime, "ASSISTANT_SEND 修改设置前", headers=headers)
        changed = await client.patch(
            "/api/assistant",
            headers=headers,
            json={"config_json": {"context": {"model": new_model, "plugins": ["scheduled-tasks"]}}},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["assistant"]["thread_id"] == thread_id
        after = await submit(runtime, "ASSISTANT_SEND 修改设置后", headers=headers)
        assert any(
            item["turn_id"] == after["turn_id"] and "ASSISTANT_SETTINGS_PLUGIN_ACTIVE" in json.dumps(item["content"])
            for item in await _conversation(runtime)
        )
        cleared = await client.patch("/api/assistant", headers=headers, json={"config_json": {"context": {"model": "", "skills": []}}})
        assert cleared.status_code == 200, cleared.text
        inherited = await submit(runtime, "ASSISTANT_SEND 清空后沿用默认模型", headers=headers)
        reread = await client.get("/api/assistant/settings", headers=headers)
        assert reread.status_code == 200 and reread.json()["context"]["model"] == ""
        assert reread.json()["context"]["skills"] == []

        for receipt, model, plugin_ids in (
            (before, runtime["model"], []),
            (after, new_model, ["scheduled-tasks"]),
            (inherited, runtime["model"], ["scheduled-tasks"]),
        ):
            row = await db.fetchrow(
                """
                SELECT r.thread_id, r.status, r.manifest, r.first_model_request_at
                FROM agent_turns t JOIN agent_runs r ON r.id = t.result_run_id
                WHERE t.id = $1
                """,
                receipt["turn_id"],
            )
            assert row and (row["thread_id"], row["status"]) == (thread_id, "completed")
            assert row["first_model_request_at"] is not None
            manifest = json.loads(row["manifest"])
            assert manifest["model"]["spec"] == model
            assert [entry["id"] for entry in manifest["resources"]["plugins"]] == plugin_ids
            skill_slugs = {entry["slug"] for entry in manifest["resources"]["skills"]}
            assert ("chat-widgets" in skill_slugs) == (receipt != inherited)


async def test_assistant_new_turn_loads_recent_text_keeps_full_batch_and_omits_old_attachments(assistant_runtime):
    """近期文字及完整本批进入模型，旧附件与轨迹退出，Memory 关闭不影响自动近期上下文。"""
    r = assistant_runtime
    files = []
    for name, content in (("old-short-context.txt", b"OLD_ATTACHMENT_BYTES"), ("current-short-context.txt", b"CURRENT_ATTACHMENT_BYTES")):
        response = await r["client"].post("/api/v1/agents/files", headers=r["headers"], files={"file": (name, content, "text/plain")})
        assert response.status_code == 201, response.text
        files.append(response.json())

    old = await submit(r, "ASSISTANT_SILENT OLD_BATCH_ATTACHMENT_CONTEXT", attachment_file_ids=[files[0]["id"]])
    sent = await submit(r, "ASSISTANT_SEND 请回答")
    current = await submit(
        r,
        "ASSISTANT_SHORT_BATCH_FIRST",
        following_messages=["ASSISTANT_SHORT_BATCH_SECOND"],
        attachment_file_ids=[files[1]["id"]],
    )

    assert len({old["turn_id"], sent["turn_id"], current["turn_id"]}) == 3
    thread = r["assistant"]["thread_id"]
    items = await _items(r)
    delivered = next(item for item in items if item["type"] == "function_call_output" and item["call_id"] == "batch-send")
    assert delivered["status"] == "completed" and "SHORT_BATCH_AND_SELF_READ_VERIFIED" in str(delivered["output"])
    assert {"batch-search", "batch-read"} <= {item["call_id"] for item in items if item["type"] == "function_call"}
    visible = await _conversation(r)
    assert "ASSISTANT_INTERNAL_SILENT_CONTENT" not in str(visible)
    assert [item["content"][0]["text"] for item in visible if item["role"] == "assistant"] == [
        "这是通过 send 发出的消息。",
        "SHORT_BATCH_AND_SELF_READ_VERIFIED",
    ]
    originals = await r["db"].fetch(
        "SELECT content FROM messages WHERE source_input_id=ANY($1::varchar[]) ORDER BY id", [old["input_id"], current["input_id"]]
    )
    assert [row["content"] for row in originals] == [
        "ASSISTANT_SILENT OLD_BATCH_ATTACHMENT_CONTEXT",
        "ASSISTANT_SHORT_BATCH_FIRST",
        "ASSISTANT_SHORT_BATCH_SECOND",
    ]
    memory = user_workspace_dir(r["user"]["uid"]) / "agents/MEMORY.md"
    memory.write_text("ASSISTANT_SHARED_MEMORY_EXCLUDED\n", encoding="utf-8")
    disabled = await r["client"].put("/api/user/config", headers=r["headers"], json={"enable_memory": False})
    assert disabled.status_code == 200, disabled.text
    no_memory = await submit(r, "ASSISTANT_RECENT_NO_MEMORY")
    result = await r["db"].fetchval(
        "SELECT content FROM messages WHERE run_id=$1 AND role='assistant' ORDER BY id DESC LIMIT 1", no_memory["run_id"]
    )
    assert result == "RECENT_CONTEXT_WITHOUT_MEMORY_VERIFIED"
    assert (
        await r["db"].fetchval(
            "SELECT count(*) FROM messages m JOIN sessions s ON s.id=m.session_record_id "
            "WHERE s.thread_id=$1 AND m.role='assistant' AND m.content=ANY($2::text[])",
            thread,
            ["这是通过 send 发出的消息。", "SHORT_BATCH_AND_SELF_READ_VERIFIED"],
        )
        == 0
    )
    assert (
        await r["db"].fetchval(
            "SELECT count(*) FROM messages m JOIN sessions s ON s.id=m.session_record_id "
            "WHERE s.thread_id=$1 AND m.content='ASSISTANT_SILENT OLD_BATCH_ATTACHMENT_CONTEXT'",
            thread,
        )
        == 1
    )


@pytest.mark.parametrize("failure", [False, True])
async def test_assistant_delegates_root_without_project_or_configuration_inheritance(assistant_runtime, failure):
    """独立任务使用普通 Backend、无项目选择、独立目录，并回读成功文件或失败终态。"""
    r = assistant_runtime
    updated = await r["client"].patch(
        "/api/assistant", headers=r["headers"], json={"config_json": {"context": {"system_prompt": "ASSISTANT_PRIVATE_PREFERENCE"}}}
    )
    assert updated.status_code == 200, updated.text
    accepted = await submit(r, "ASSISTANT_DELEGATE " + ("FAIL_TASK" if failure else "请写任务记录"))
    task = None
    for _ in range(150):
        tasks = await r["client"].get("/api/assistant/sessions", headers=r["headers"])
        assert tasks.status_code == 200, tasks.text
        rows = tasks.json()["sessions"]
        if rows and rows[0]["turn_status"] in {"completed", "failed"}:
            task = rows[0]
            break
        await asyncio.sleep(0.2)
    assert task is not None, tasks.text
    assert task["turn_status"] == ("failed" if failure else "completed"), task
    row = await r["db"].fetchrow(
        "SELECT s.*,p.selection_status,p.directory_mode,p.workdir_path,a.backend_id,a.config_json AS agent_config "
        "FROM sessions s JOIN projects p ON p.id=s.project_id JOIN agents a ON a.slug=s.agent_id "
        "WHERE s.thread_id=$1",
        task["session_id"],
    )
    assert row["parent_thread_id"] is None and row["tree_root_thread_id"] == task["session_id"]
    assert row["backend_id"] == "ChatbotAgent"
    assert row["selection_status"] == "implicit" and row["directory_mode"] == "managed"
    assert row["project_id"] != r["assistant"]["project_id"] and row["workdir_path"] != "agents/assistant"
    snapshot = json.loads(row["config_snapshot"])
    agent_context = json.loads(row["agent_config"])["context"]
    assert snapshot["system_prompt"] == agent_context.get("system_prompt", "You are a helpful assistant.")
    assert '"send"' not in json.dumps(snapshot) and "ASSISTANT_PRIVATE_PREFERENCE" not in str(snapshot)
    if not failure:
        assert (
            user_workspace_dir(r["user"]["uid"]) / row["workdir_path"] / "assistant-task-proof.txt"
        ).read_text() == "ASSISTANT_EXECUTOR_FILE_OK"
    # 委派结果可查，未订阅自动回报时不额外唤醒。
    assert await r["db"].fetchval("SELECT count(*) FROM agent_inputs WHERE thread_id=$1", r["assistant"]["thread_id"]) == 1
    assert accepted["run_id"] == row["created_by_run_id"]
    other = await r["client"].get("/api/assistant/sessions", headers=r["admin"])
    assert other.status_code == 404 or task["session_id"] not in str(other.json())


@pytest_asyncio.fixture
async def nested_assistant_runtime(assistant_runtime):
    """为孙级会话用例临时允许两层协作，独立恢复生效配置。"""
    client, admin = assistant_runtime["client"], assistant_runtime["admin"]
    previous = (await client.get("/api/system/config", headers=admin)).json()["max_cooperation_depth"]
    try:
        await _set_options(client, admin, {"max_cooperation_depth": 2})
        yield assistant_runtime
    finally:
        await _set_options(client, admin, {"max_cooperation_depth": previous})


async def test_assistant_delegation_descendants_resume_only_their_exact_human_waits(nested_assistant_runtime):
    """两个后代同时等待时分别自动回报，并按各自等待点恢复真实执行。"""
    r = nested_assistant_runtime
    thread = r["assistant"]["thread_id"]
    await submit(r, "ASSISTANT_DELEGATION_ATTENTION 委派处理，仅异常回报。")
    rows = {}
    for _ in range(200):
        response = await r["client"].get("/api/assistant/sessions", headers=r["headers"])
        assert response.status_code == 200, response.text
        rows = {row["name"]: row for row in response.json()["sessions"]}
        waiting = {name: (row["turn_status"], row["waiting_for"]) for name, row in rows.items()}
        if waiting == {
            "assistant_attention": ("waiting", "cooperation"),
            "attention_child": ("waiting", "answer"),
            "attention_grandchild": ("waiting", "approval"),
        }:
            break
        await asyncio.sleep(0.2)
    else:
        pytest.fail(f"直属委派树未呈现精确人工等待：{waiting}")
    root, child, grandchild = [rows[name] for name in ("assistant_attention", "attention_child", "attention_grandchild")]
    assert root["parent_session_id"] is None
    assert child["parent_session_id"] == root["session_id"] and grandchild["parent_session_id"] == child["session_id"]
    assert {row["tree_root_session_id"] for row in rows.values()} == {root["session_id"]}

    async def waitpoint(row):
        turn = await _get(r, f"/api/v1/agents/sessions/{row['session_id']}/turns/{row['turn_id']}")
        return turn["yuxi"]["waitpoint"]

    async def snapshot():
        return await r["db"].fetch(
            "SELECT id,status,current_run_id,waitpoint FROM agent_turns WHERE id=ANY($1::varchar[]) ORDER BY id",
            [row["turn_id"] for row in rows.values()],
        )

    child_wait, grandchild_wait = await waitpoint(child), await waitpoint(grandchild)
    original_waits = await snapshot()
    for row in (child, grandchild):
        navigation = await _get(r, f"/api/agent/threads/{row['session_id']}/navigation")
        assert navigation["session_id"] == row["session_id"]
    assert await snapshot() == original_waits
    report = await r["db"].fetchrow(
        "SELECT w.id,w.target_input_id FROM session_wakeups w JOIN agent_inputs i ON i.id=w.target_input_id "
        "WHERE w.thread_id=$1 AND w.kind='delegation_report' AND i.thread_id=$2 AND i.turn_id=$3",
        thread,
        root["session_id"],
        root["turn_id"],
    )
    assert report is not None
    attention_query = (
        "SELECT i.id,i.turn_id,i.origin_metadata FROM agent_inputs i JOIN session_wakeups w ON w.input_id=i.id "
        "WHERE i.thread_id=$1 AND i.source='assistant_wakeup' AND w.kind='delegation_attention' "
        "AND i.origin_metadata ->> 'report_wakeup_id'=$2"
    )
    async with asyncio.timeout(40):
        while True:
            notices = await r["db"].fetch(attention_query, thread, report["id"])
            if len(notices) >= 2 and all(notice["turn_id"] for notice in notices):
                break
            await asyncio.sleep(0.2)
    assert len(notices) == 2 and len({row["id"] for row in notices}) == 2
    observed = [json.loads(notice["origin_metadata"]) for notice in notices]
    assert {(row["target_thread_id"], row["target_turn_id"], row["waitpoint_id"], row["waitpoint_kind"]) for row in observed} == {
        (child["session_id"], child["turn_id"], child_wait["id"], "answer"),
        (grandchild["session_id"], grandchild["turn_id"], grandchild_wait["id"], "approval"),
    }
    assert all(
        row["trigger"] == "task_requires_action"
        and (row["session_id"], row["turn_id"], row["input_id"]) == (root["session_id"], root["turn_id"], report["target_input_id"])
        for row in observed
    )
    for notice in notices:
        terminal = await wait_for_terminal_turn(
            r["client"], r["headers"], thread, notice["turn_id"], timeout=40, session_prefix=ASSISTANT_SESSIONS
        )
        assert terminal["status"] == "completed", terminal
    notice_turns = {notice["turn_id"] for notice in notices}
    published = [item for item in await _conversation(r) if item.get("turn_id") in notice_turns]
    assert len(published) == 2 and all(item["role"] == "assistant" for item in published)
    assert {item["content"][0]["text"] for item in published} == {"请确认后代任务的输出格式", "请审批孙级任务的命令执行。"}

    async def resume(row, point, **response):
        event = {"type": "yuxi.session.input.resume", "turn_id": row["turn_id"], "waitpoint_id": point["id"], "response": response}
        accepted = await r["client"].post(
            f"/api/v1/agents/sessions/{row['session_id']}/events",
            headers={**r["headers"], "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [event]},
        )
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["turn_id"] == row["turn_id"] and accepted.json()["run_id"] != row["current_run_id"]

    await resume(child, child_wait, type="answer", answers=[{"question_id": "attention-choice", "answer": "short"}])
    assert await waitpoint(grandchild) == grandchild_wait
    assert await r["db"].fetchval("SELECT current_run_id FROM agent_turns WHERE id=$1", root["turn_id"]) == root["current_run_id"]
    decision = {"call_id": grandchild_wait["calls"][0]["call_id"], "decision": "approve"}
    await resume(grandchild, grandchild_wait, type="approval", decisions=[decision])
    for row, output in (
        (grandchild, "ASSISTANT_ATTENTION_GRANDCHILD_RESULT"),
        (child, "ASSISTANT_ATTENTION_CHILD_RESULT"),
        (root, "ASSISTANT_ATTENTION_ROOT_RESULT"),
    ):
        completed = await wait_for_terminal_turn(r["client"], r["headers"], row["session_id"], row["turn_id"], timeout=90)
        assert completed["status"] == "completed", completed
        stored = await r["db"].fetchrow(
            "SELECT t.result_run_id,r.turn_id,m.run_id,m.content FROM agent_turns t "
            "JOIN agent_runs r ON r.id=t.result_run_id JOIN messages m ON m.id=r.output_message_id WHERE t.id=$1",
            row["turn_id"],
        )
        assert stored["turn_id"] == row["turn_id"] and stored["run_id"] == stored["result_run_id"]
        assert stored["content"] == output
    async with asyncio.timeout(15):
        while (await r["db"].fetchval("SELECT status FROM session_wakeups WHERE id=$1", report["id"])) == "pending":
            await asyncio.sleep(0.2)
    assert await r["db"].fetchval("SELECT status FROM session_wakeups WHERE id=$1", report["id"]) == "skipped"
    assert await r["db"].fetchval("SELECT count(*) FROM agent_inputs WHERE thread_id=$1", thread) == 3
    assert len(await r["db"].fetch(attention_query, thread, report["id"])) == 2


async def test_assistant_journal_appends_and_recalls_old_entries_without_agents_injection(assistant_runtime):
    """关闭共享 Memory 时，worker 仍读取更新后的待办、追加当日日记，并按需检索旧记录。"""
    r = assistant_runtime
    response = await r["client"].put("/api/user/config", headers=r["headers"], json={"enable_memory": False})
    assert response.status_code == 200, response.text
    root = user_workspace_dir(r["user"]["uid"])
    workdir = root / "agents/assistant"
    (root / "agents/AGENTS.md").write_text("GLOBAL_AGENTS_FORBIDDEN\n")
    (root / "agents/USER.md").write_text("USER_CONTEXT_PROOF\n")
    (workdir / "AGENTS.md").write_text("LOCAL_AGENTS_FORBIDDEN\n")
    shared = root / "agents/MEMORY.md"
    shared.write_text("USER_SHARED_MEMORY_UNCHANGED\n")
    today = shanghai_now().date()
    diary = workdir / "memory" / f"{today:%Y-%m-%d}.md"
    diary.write_text("# 已有日记\n\n保留此行原始记录。\n")
    old = workdir / "memory/2001-01-01.md"
    old.write_text("orion-choice: HISTORICAL_DECISION_PROOF，来源旧报告。\n")

    await submit(r, "ASSISTANT_JOURNAL_WRITE 记录本轮结果")
    saved = diary.read_text()
    assert saved.startswith("# 已有日记\n\n保留此行原始记录。\n")
    assert saved.count("JOURNAL_ENTRY_PROOF") == 1
    (workdir / "TODO.md").write_text("FRESH_TODO_WITH_MEMORY_OFF\n")
    await submit(r, "ASSISTANT_JOURNAL_RECALL 查找 orion-choice 的旧决定")
    assert [item["content"][0]["text"] for item in await _conversation(r) if item["role"] == "assistant"] == ["HISTORICAL_RECALLED"]
    assert diary.read_text() == saved
    assert old.read_text() == "orion-choice: HISTORICAL_DECISION_PROOF，来源旧报告。\n"
    assert shared.read_text() == "USER_SHARED_MEMORY_UNCHANGED\n"
    assert (workdir / "AGENTS.md").read_text() == "LOCAL_AGENTS_FORBIDDEN\n"


@pytest.mark.parametrize("assistant_runtime", ["public-key"], indirect=True)
async def test_assistant_media_persists_order_and_authorized_file_bytes(assistant_runtime):
    """纯图片和混合消息经 worker 持久化，下载回读文件字节；非法路径不会形成成功消息。"""
    r = assistant_runtime
    root = user_workspace_dir(r["user"]["uid"]) / "agents/assistant"
    image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0l8AAAAASUVORK5CYII=")
    (root / "proof.png").write_bytes(image)
    (root / "proof.txt").write_text("ASSISTANT_MEDIA_FILE_BYTES\n")
    thread = r["assistant"]["thread_id"]
    client = r["client"]
    session_path = f"{ASSISTANT_SESSIONS}/{thread}"
    web = r["web_headers"]
    personal_key = r["headers"]
    for headers in (web, personal_key):
        response = await client.get(session_path, headers=headers)
        assert response.status_code == 200 and response.json()["id"] == thread
    discovery = "/api/v1/agents/me/assistant"
    assert set(r["assistant"]) == {"thread_id", "name"}
    for method in ("GET", "PUT"):
        replayed = await client.request(method, discovery, headers=personal_key)
        assert replayed.json()["assistant"] == r["assistant"]
    denied_headers = []
    for scope in ({"app_id": f"mobile-{thread}", "access_level": "agents"}, {"access_level": "knowledge"}):
        issued = await client.post("/api/user/apikey/", headers=web, json={"request_id": str(uuid.uuid4()), "name": "受限密钥", **scope})
        assert issued.status_code == 200, issued.text
        denied_headers.append({"Authorization": "Bearer " + issued.json()["secret"]})
    forged_identity = {**personal_key, "X-End-User-Id": "foreign"}
    app_key, knowledge_key = denied_headers
    for method in ("GET", "PUT"):
        denied = await client.request(method, discovery, headers=app_key)
        assert denied.status_code == 403, denied.text
    assert (await client.get(discovery, headers=forged_identity)).status_code == 403
    for headers, status in ((app_key, 403), (knowledge_key, 403), (forged_identity, 403), (r["admin"], 404)):
        response = await client.get(session_path + "/conversation", headers=headers)
        assert response.status_code == status, response.text
        response = await client.post(
            session_path + "/events",
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [{"type": "agent.session.input.message", "input": [public_message("无权提交")]}]},
        )
        assert response.status_code == status, response.text
    assistant = (await client.get("/api/assistant", headers=web)).json()["assistant"]
    other = await client.post(
        "/api/v1/agents/sessions",
        headers={**personal_key, "Idempotency-Key": str(uuid.uuid4())},
        json={"agent_id": assistant["agent_id"], "project_id": assistant["project_id"]},
    )
    assert other.status_code == 201, other.text
    other_path = f"{ASSISTANT_SESSIONS}/{other.json()['id']}"
    assert (await client.get(other_path, headers=personal_key)).status_code == 404
    assert (await client.get(other_path + "/events", headers=personal_key)).status_code == 404
    assert (await client.get("/api/assistant", headers=personal_key)).status_code == 403

    await submit(r, "ASSISTANT_MEDIA IMAGE_ONLY", headers=web)
    for scenario in ("MIXED", "INVALID_PATH", "PUBLIC_URLS"):
        await submit(r, "ASSISTANT_MEDIA " + scenario)
    outputs = [item for item in await _items(r) if item["type"] == "function_call_output" and item["call_id"] == "media-send"]
    assert [item["status"] for item in outputs] == ["completed", "completed", "failed", "completed"]
    bodies = [json.loads(item["output"]) for item in outputs[:2]]
    assert [part["type"] for part in bodies[0]["parts"]] == ["image"]
    assert [part["type"] for part in bodies[1]["parts"]] == ["image", "text", "file"]
    assert bodies[1]["parts"][1]["text"] == "媒体交付说明"
    assert bodies[1]["parts"][0]["mime_type"] == "image/png"
    remote = json.loads(outputs[3]["output"])["parts"]
    assert remote[:3] == [
        {"type": "image", "url": "https://media.example.com/photo?width=800", "name": "photo"},
        {"type": "audio", "url": "https://media.example.com/listen", "name": "listen"},
        {"type": "video", "url": "https://media.example.com/watch", "name": "watch"},
    ]
    assert remote[3]["type"] == "file" and remote[3]["path"].endswith("/proof.txt")
    recent = await client.get("/api/agent/artifacts/recent", headers=web)
    assert recent.status_code == 200, recent.text
    assert [(item["thread_id"], item["name"]) for item in recent.json()["items"]] == [(thread, "proof.txt"), (thread, "proof.png")]
    delivered = [(item["turn_id"], item["parts"]) for item in await _conversation(r) if item["role"] == "assistant"]
    assert delivered == [
        (output["turn_id"], [part])
        for output in outputs
        if output["status"] == "completed"
        for part in json.loads(output["output"])["parts"]
    ]
    for name, content in (("proof.png", image), ("proof.txt", b"ASSISTANT_MEDIA_FILE_BYTES\n")):
        path = "home/user/workspace/agents/assistant/" + name
        response = await r["client"].get(f"{session_path}/artifacts/{path}?download=true", headers=r["headers"])
        assert response.status_code == 200 and response.content == content
        denied = await r["client"].get(f"{session_path}/artifacts/{path}", headers=r["admin"])
        assert denied.status_code in {403, 404}


async def _scheduled_turn(runtime, occurrence):
    """核对触发记录、主会话消费和实际完成的助理模型。"""
    thread = runtime["assistant"]["thread_id"]
    assert occurrence["thread_id"] == thread
    consumed = await wait_for_consumed_input(
        runtime["client"], runtime["headers"], {"session_id": thread, "input_id": occurrence["input_id"], "turn_id": None, "run_id": None}
    )
    turn_id = consumed["turn_id"]
    terminal = await wait_for_terminal_turn(runtime["client"], runtime["headers"], thread, turn_id, timeout=60)
    assert terminal["status"] == "completed", terminal
    run = await runtime["db"].fetchrow(
        "SELECT r.manifest->'model'->>'spec' AS model, r.source, r.api_key_id FROM agent_turns t "
        "JOIN agent_runs r ON r.id=t.result_run_id WHERE t.id=$1",
        turn_id,
    )
    assert dict(run) == {"model": runtime["model"], "source": "scheduled_agent", "api_key_id": None}
    return turn_id


async def _check_scheduled_reply(runtime, turn_id, text):
    """从公开对话和 Outbox 一起核对静默与网页交付。"""
    visible = [item for item in await _conversation(runtime) if item.get("turn_id") == turn_id]
    deliveries = await runtime["db"].fetch(
        "SELECT d.message_id, d.target, d.status, q.id FROM channel_deliveries d "
        "JOIN messages m ON m.id=d.message_id LEFT JOIN channel_replies q ON q.delivery_message_id=d.message_id WHERE m.turn_id=$1",
        turn_id,
    )
    calls = await _tools(runtime, {"turn_id": turn_id})
    if text is None:
        assert "send" not in calls and not visible and not deliveries
        return
    [reply] = visible
    assert reply["role"] == "assistant" and reply["content"] == [{"type": "output_text", "text": text}]
    assert calls == ["send"]
    assert [tuple(row) for row in deliveries] == [(reply["source_message_id"], "web", "sent", None)]


@pytest.mark.parametrize("assistant_runtime", ["public-key-schedule"], indirect=True)
async def test_assistant_scheduled_reminder_delivers_in_public_conversation(assistant_runtime):
    """本人 Key 加载定时插件，真实 worker 到期后用助理模型在原会话交付。"""
    r = assistant_runtime
    thread = r["assistant"]["thread_id"]
    accepted = await submit(r, "十秒后提醒我，内容是 SCHEDULED_ASSISTANT_REMINDER")
    job = await r["db"].fetchrow(
        "SELECT id, target, reuse_thread_id, model_spec FROM scheduled_agent_jobs WHERE uid=$1 AND name='测试定时提醒'",
        r["user"]["uid"],
    )
    assert job is not None and job["target"] == "this_session" and job["reuse_thread_id"] == thread
    assert job["model_spec"] is None and r["model"] != r["ordinary_model"]
    assert await r["db"].fetchval("SELECT count(*) FROM session_wakeups WHERE thread_id=$1", thread) == 0

    follow_up = await submit(r, "ASSISTANT_SEND 定时任务到期前还能继续吗")
    assert await _tools(r, follow_up) == ["send"]
    occurrence = None
    async with asyncio.timeout(60):
        while occurrence is None:
            occurrence = await r["db"].fetchrow(
                "SELECT id, thread_id, input_id FROM scheduled_agent_runs WHERE job_id=$1 AND status='submitted'", job["id"]
            )
            if occurrence is None:
                await asyncio.sleep(0.5)
    turn_id = await _scheduled_turn(r, occurrence)
    assert len({accepted["turn_id"], follow_up["turn_id"], turn_id}) == 3
    await _check_scheduled_reply(r, turn_id, "提醒：SCHEDULED_ASSISTANT_REMINDER")


async def test_new_assistant_has_no_builtin_schedule(assistant_runtime):
    """新助理不自动创建日报或 Dreaming，普通计划由用户按需登记。"""
    jobs = (await _get(assistant_runtime, "/api/scheduled-tasks"))["jobs"]
    assert jobs == []


async def _wait_for_delegation_report(runtime):
    """回读真实委派的自动回报及最终执行状态。"""
    async with asyncio.timeout(60):
        while True:
            row = await runtime["db"].fetchrow(
                "SELECT w.id, w.target_input_id, w.observation, w.input_id, i.status AS input_status, i.turn_id, t.status AS turn_status "
                "FROM session_wakeups w JOIN agent_inputs i ON i.id=w.input_id JOIN agent_turns t ON t.id=i.turn_id "
                "WHERE w.thread_id=$1 AND w.kind='delegation_report'",
                runtime["assistant"]["thread_id"],
            )
            if row and row["turn_status"] in {"completed", "failed", "cancelled"}:
                assert row["turn_status"] == "completed", dict(row)
                return row
            await asyncio.sleep(0.2)


@pytest.mark.parametrize("missing_proof", [False, True])
async def test_assistant_task_wakeup_uses_real_worker_and_precise_result(assistant_runtime, missing_proof):
    """真实委派自动回报，交付取决于实际文件，而非执行者自述。"""
    r = assistant_runtime
    text = "ASSISTANT_WAKEUP_TASK 委派并在完成后核验"
    accepted = await submit(r, text + (" MISSING_TASK_PROOF" if missing_proof else ""))
    row = await _wait_for_delegation_report(r)
    assert row["input_status"] == "consumed" and row["turn_id"] != accepted["turn_id"]
    assert json.loads(row["observation"])["trigger"] == "task_terminal"
    thread = r["assistant"]["thread_id"]
    data = await _items(r)
    internal = [item for item in data if item.get("yuxi", {}).get("input_id") == row["input_id"]]
    assert len(internal) == 1 and "input_source" not in internal[0]["yuxi"]
    origins = await _get(r, f"/api/agent/threads/{thread}/input-origins", input_ids=row["input_id"])
    origin = origins["origins"][row["input_id"]]
    assert origin["kind"] == "wakeup" and origin["title"] and origin["content"]
    assert await r["db"].fetchval("SELECT external_id FROM agent_inputs WHERE id=$1", row["input_id"]) == row["id"]
    events = await _turn_events(r, row["turn_id"])
    assert any(row["input_id"] in event["input_ids"] for event in events if event["type"] == "yuxi.session.run.created")
    snapshot = await _get(r, f"/api/v1/agents/sessions/{thread}/inputs/{row['input_id']}")
    assert "input_source" not in snapshot["items"][0]["yuxi"]
    assert not {"source", "channel", "external_id"}.intersection(snapshot)

    outputs = [item for item in data if item["type"] == "function_call_output" and item["call_id"] == "task-delivery"]
    assert len(outputs) == 1 and outputs[0]["status"] == "completed"
    evidence = [item for item in data if item["type"] == "function_call_output" and item["call_id"] == "task-evidence"]
    assert len(evidence) == 1
    result = await r["db"].fetchrow(
        "SELECT i.thread_id,t.result_run_id FROM agent_inputs i JOIN agent_turns t ON t.id=i.turn_id WHERE i.id=$1", row["target_input_id"]
    )
    observed = json.loads(row["observation"])
    assert observed["result_run_id"] == result["result_run_id"] and result["thread_id"] != thread
    project = await r["db"].fetchval(
        "SELECT p.workdir_path FROM projects p JOIN sessions s ON s.project_id=p.id WHERE s.thread_id=$1", result["thread_id"]
    )
    proof = user_workspace_dir(r["user"]["uid"]) / project / "assistant-task-proof.txt"
    if missing_proof:
        assert not proof.exists()
        assert "WAKEUP_RESULT_MISSING" in outputs[0]["output"]
    else:
        assert proof.read_text() == "ASSISTANT_EXECUTOR_FILE_OK"
        assert "ASSISTANT_EXECUTOR_FILE_OK" in evidence[0]["output"]
        delivery = json.loads(outputs[0]["output"])
        assert delivery["content"] == "WAKEUP_RESULT_VERIFIED"
        path = f"home/user/workspace/{project}/assistant-task-proof.txt"
        assert any(part["type"] == "file" and part["path"] == f"/{path}" for part in delivery["parts"])
        download = await r["client"].get(f"{ASSISTANT_SESSIONS}/{thread}/artifacts/{path}?download=true", headers=r["headers"])
        assert download.status_code == 200 and download.content == b"ASSISTANT_EXECUTOR_FILE_OK"


async def wait_inbox_input(runtime, inbox_id):
    """从持久收件关联等到Input，再复用正式HTTP消费观察。"""
    input_id = None
    async with asyncio.timeout(40):
        while input_id is None:
            input_id = await runtime["db"].fetchval("SELECT input_id FROM agent_inbox WHERE id=$1", inbox_id)
            if input_id is None:
                await asyncio.sleep(0.2)
    return await wait_for_consumed_input(
        runtime["client"],
        runtime["headers"],
        {"session_id": runtime["assistant"]["thread_id"], "input_id": input_id, "turn_id": None, "run_id": None},
    )


async def test_assistant_keeps_cooperation_input_internal_and_replies_to_next_user_request(assistant_runtime):
    """协作消息沿正常 Input 调度，保留来源且不触发用户确认或扩大授权。"""
    r = assistant_runtime
    thread = r["assistant"]["thread_id"]
    created = await r["client"].post(
        "/api/v1/agents/sessions",
        headers={**r["headers"], "Idempotency-Key": str(uuid.uuid4())},
        json={"agent_id": "default-chatbot", "input": [public_message(f"ASSISTANT_COOP_SEND_TO {thread}")]},
    )
    assert created.status_code == 201, created.text
    sender = created.json()["id"]
    receipt = await wait_for_consumed_input(r["client"], r["headers"], created.json()["yuxi"]["receipt"])
    terminal = await wait_for_terminal_turn(r["client"], r["headers"], sender, receipt["turn_id"], timeout=60)
    assert terminal["status"] == "completed", terminal
    [internal] = await r["db"].fetch("SELECT id,source,channel,origin_metadata,messages FROM agent_inputs WHERE thread_id=$1", thread)
    assert (internal["source"], internal["channel"]) == ("cooperation", "internal")
    assert json.loads(internal["origin_metadata"])["created_by_run_id"] == receipt["run_id"]
    assert json.loads(internal["messages"])[0]["content"][0]["text"] == COOP_INTERNAL_NOTE
    consumed = await wait_for_consumed_input(
        r["client"],
        r["headers"],
        {"session_id": thread, "input_id": internal["id"], "turn_id": None, "run_id": None},
        session_prefix=ASSISTANT_SESSIONS,
    )
    settled = await wait_for_terminal_turn(
        r["client"], r["headers"], thread, consumed["turn_id"], timeout=60, session_prefix=ASSISTANT_SESSIONS
    )
    assert settled["status"] == "completed", settled
    output = await r["db"].fetchval(
        "SELECT m.content FROM agent_turns t JOIN agent_runs r ON r.id=t.result_run_id "
        "JOIN messages m ON m.id=r.output_message_id WHERE t.id=$1",
        consumed["turn_id"],
    )
    assert output == "COOP_REFERENCE_ONLY"
    origins = await _get(r, f"/api/agent/threads/{thread}/input-origins", input_ids=internal["id"])
    origin = origins["origins"][internal["id"]]
    assert origin["kind"] == "session" and origin["target"]["session_id"] == sender
    assert await _conversation(r) == []

    accepted = await submit(r, "ASSISTANT_COOP_CHECK 只记录该反馈。")
    user, ack = await _conversation(r)
    assert user["role"] == "user" and ack["role"] == "assistant" and ack["turn_id"] == accepted["turn_id"]
    assert ack["content"] == [{"type": "output_text", "text": "已收到，只记录该反馈。"}]
    assert COOP_INTERNAL_NOTE not in str((user, ack))
    assert not await r["db"].fetchval("SELECT EXISTS (SELECT 1 FROM sessions WHERE created_by_run_id=$1)", accepted["run_id"])


async def test_github_pr_discussion_comment_keeps_reference_without_new_work(assistant_runtime, tmp_path):
    """参考评论保留原件，助理核实原委派后静默结束，无新任务输入。"""
    # 独立运行本文件时也要加载部署入口，注册真实的 GitHub 收件接收端。
    from yuxi.modules.assistant.services import github_inbox  # noqa: F401

    r = assistant_runtime
    thread = r["assistant"]["thread_id"]
    accepted = await submit(
        r, "ASSISTANT_PR_HANDOFF 委派审阅 https://github.com/xerrors/Yuxi/pull/27 并持续跟踪；仅异常回报，后续评论仅供参考。"
    )
    target = await r["db"].fetchval("SELECT thread_id FROM sessions WHERE created_by_run_id=$1", accepted["run_id"])
    assert target
    child = await r["db"].fetchrow("SELECT id, messages::text AS mandate FROM agent_inputs WHERE thread_id=$1", target)
    pr = "https://github.com/xerrors/Yuxi/pull/27"
    assert pr in child["mandate"] and "后续评论仅供参考" in child["mandate"]
    item = user_workspace_dir(r["user"]["uid"]) / "agents/assistant/tasks/review-pr.md"
    assert f"input:{target}/{child['id']}" in item.read_text() and pr in item.read_text()
    child_input = await wait_for_consumed_input(
        r["client"], r["headers"], {"session_id": target, "input_id": child["id"], "turn_id": None, "run_id": None}
    )
    completed = await wait_for_terminal_turn(r["client"], r["headers"], target, child_input["turn_id"], timeout=60)
    assert completed["status"] == "completed", completed
    before = await _conversation(r)
    comments = []
    link = f"{pr}#issuecomment-42"

    def github_response(request):
        """仅按仓库顶层讨论接口的协议返回评论。"""
        assert request.url.path == "/repos/xerrors/Yuxi/issues/comments"
        return httpx.Response(200, json=comments)

    load_models()
    pg_manager.initialize()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(github_response)) as github:
            state = tmp_path / "comments.db"
            await poll(github, pg_manager.get_async_session_context, r["user"]["uid"], state, feed="issues/comments")
            comments.append(
                {
                    "id": 42,
                    "created_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "html_url": link,
                    "user": {"login": "reviewer"},
                    "issue_url": "https://api.github.com/repos/xerrors/Yuxi/issues/27",
                    "body": "ASSISTANT_PR_DISCUSSION_NOTE 仅补充兼容性资料",
                }
            )
            await poll(github, pg_manager.get_async_session_context, r["user"]["uid"], state, feed="issues/comments")
    finally:
        await pg_manager.close()

    [letter] = await r["db"].fetch("SELECT id,source_url,content FROM agent_inbox WHERE thread_id=$1 AND source='github'", thread)
    assert letter["source_url"] == link and "评论作者：reviewer" in letter["content"] and "仅补充兼容性资料" in letter["content"]
    event = await wait_inbox_input(r, letter["id"])
    terminal = await wait_for_terminal_turn(r["client"], r["headers"], thread, event["turn_id"], timeout=60)
    assert terminal["status"] == "completed", terminal
    output = await r["db"].fetchval(
        "SELECT m.content FROM agent_turns t JOIN agent_runs r ON r.id=t.result_run_id "
        "JOIN messages m ON m.id=r.output_message_id WHERE t.id=$1",
        event["turn_id"],
    )
    assert output == "PR_REFERENCE_KEPT_IN_INBOX"
    assert await r["db"].fetchval("SELECT count(*) FROM agent_inputs WHERE thread_id=$1", target) == 1
    assert await r["db"].fetchval("SELECT count(*) FROM agent_turns WHERE thread_id=$1", target) == 1
    assert await _conversation(r) == before


@pytest.mark.parametrize("assistant_runtime", ["inbox"], indirect=True)
async def test_inbox_receives_while_stopped_and_missing_model_then_worker_recovers_silently(assistant_runtime):
    """真实调试入口保留不可运行事件，配置恢复后原事件经过worker且静默无未读。"""
    r = assistant_runtime
    thread = r["assistant"]["thread_id"]

    async def control(action):
        response = await r["client"].post(
            f"/api/v1/agents/sessions/{thread}/events",
            headers={**r["headers"], "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [{"type": f"yuxi.session.tree.{action}"}]},
        )
        assert response.status_code == 202, response.text

    await control("stop")
    await _set_options(r["client"], r["admin"], {"assistant_model": ""})
    payload = {"request_id": str(uuid.uuid4()), "title": "外部调试事实", "content": "ASSISTANT_SILENT 只核对事件价值。"}
    accepted = await r["client"].post("/api/assistant/inbox/debug", headers=r["headers"], json=payload)
    assert accepted.status_code == 200, accepted.text
    row = accepted.json()
    summary = (await r["client"].get("/api/assistant/inbox", headers=r["headers"])).json()
    [pending] = summary["events"]
    assert pending["inbox_id"] == row["inbox_id"] and pending["input_id"] is None and summary["queue"]["paused"]
    replay = await r["client"].post("/api/assistant/inbox/debug", headers=r["headers"], json=payload)
    assert replay.status_code == 200 and replay.json()["inbox_id"] == row["inbox_id"]
    # 跨过一个实际扫描周期，证明后台事件不会自行恢复用户的停止意图。
    await asyncio.sleep(5.5)
    assert await r["db"].fetchval("SELECT count(*) FROM agent_inputs WHERE thread_id=$1", thread) == 0
    assert await r["db"].fetchval("SELECT stopped FROM session_cooperation_runtimes WHERE tree_root_thread_id=$1", thread)
    await control("continue")
    async with asyncio.timeout(20):
        while True:
            error = await r["db"].fetchval("SELECT delivery_error FROM agent_inbox WHERE id=$1", row["inbox_id"])
            if error:
                assert "模型" in error
                break
            await asyncio.sleep(0.2)
    assert await r["db"].fetchval("SELECT input_id FROM agent_inbox WHERE id=$1", row["inbox_id"]) is None
    await _set_options(r["client"], r["admin"], {"assistant_model": r["model"]})
    consumed = await wait_inbox_input(r, row["inbox_id"])
    terminal = await wait_for_terminal_turn(r["client"], r["headers"], thread, consumed["turn_id"], timeout=60)
    assert terminal["status"] == "completed", terminal
    persisted = await r["db"].fetchrow("SELECT kind,source,channel,external_id FROM agent_inputs WHERE id=$1", consumed["input_id"])
    assert tuple(persisted) == ("follow_up", "assistant_inbox", "inbox", row["inbox_id"])
    assert await r["db"].fetchval("SELECT count(*) FROM agent_input_receipts WHERE input_id=$1", consumed["input_id"]) == 1
    assert await r["db"].fetchval("SELECT count(*) FROM agent_inbox WHERE thread_id=$1", thread) == 1
    assert not (await _get(r, f"/api/v1/agents/sessions/{thread}"))["yuxi"]["unread"]
    [event] = (await _get(r, "/api/assistant/inbox"))["events"]
    assert event["input_id"] == consumed["input_id"] and event["turn_id"] == terminal["id"]
    assert event["result_run_id"] == terminal["yuxi"]["result_run_id"] and event["execution_status"] == "completed"
    assert event["error"] is None and "output" not in event
    origins = await _get(r, f"/api/agent/threads/{thread}/input-origins", input_ids=consumed["input_id"])
    assert origins["origins"][consumed["input_id"]]["kind"] == "inbox"


@pytest.mark.parametrize("assistant_runtime", ["inbox"], indirect=True)
@pytest.mark.parametrize("failure", [False, True])
async def test_inbox_worker_uses_explicit_delivery_and_never_reruns_failed_event(assistant_runtime, failure):
    """成功交付进入用户消息，失败保留关联与错误，后台重扫不生成第二次执行。"""
    r = assistant_runtime
    thread = r["assistant"]["thread_id"]
    payload = {
        "request_id": str(uuid.uuid4()),
        "title": "待处理的新事件",
        "content": "ASSISTANT_TASK_FAIL" if failure else "ASSISTANT_SEND 请通知有价值的进展。",
    }
    response = await r["client"].post("/api/assistant/inbox/debug", headers=r["headers"], json=payload)
    assert response.status_code == 200, response.text
    row = response.json()
    consumed = await wait_inbox_input(r, row["inbox_id"])
    terminal = await wait_for_terminal_turn(r["client"], r["headers"], thread, consumed["turn_id"], timeout=60)
    assert terminal["status"] == ("failed" if failure else "completed"), terminal
    [event] = (await _get(r, "/api/assistant/inbox"))["events"]
    assert event["input_id"] == consumed["input_id"] and event["turn_id"] == consumed["turn_id"]
    assert bool(event["error"]) is failure and "output" not in event
    if failure:
        await asyncio.sleep(5.5)
    else:
        [delivered] = await _conversation(r)
        assert delivered["role"] == "assistant" and delivered["content"][0]["text"] == "这是通过 send 发出的消息。"
    assert await r["db"].fetchval("SELECT count(*) FROM agent_inputs WHERE thread_id=$1", thread) == 1
    assert await r["db"].fetchval("SELECT count(*) FROM agent_turns WHERE thread_id=$1", thread) == 1
    replay = await r["client"].post("/api/assistant/inbox/debug", headers=r["headers"], json=payload)
    assert replay.status_code == 200 and replay.json()["inbox_id"] == row["inbox_id"]


async def test_assistant_lookup_in_same_session_delivers_only_verified_reply(assistant_runtime):
    """前轮曾拒绝查人。再次查询只留草稿，随后明确发送时才新增一条回复。"""
    r = assistant_runtime
    await submit(r, "ASSISTANT_DIRECTORY_OLD 帮我查用户")
    query = f"ASSISTANT_DIRECTORY_LOOKUP {r['user']['uid']} 请再查一次"
    previous = "我现在只有 send，无法查询用户。"
    for text, tools, replies in [
        (query + " ONLY_DRAFT", ["list_users"], [previous]),
        (query, ["list_users", "send"], [previous, "已查到，助理已启用。"]),
    ]:
        assert await _tools(r, await submit(r, text)) == tools
        visible = await _conversation(r)
        assert "内部草稿" not in str(visible)
        assert [item["content"][0]["text"] for item in visible if item["role"] == "assistant"] == replies


async def test_assistant_mail_round_trip_through_both_personal_inboxes(assistant_runtime):
    """同一部署的两个普通用户经真实工具查人、发信，再由收件人引用原件要求回信。"""
    sender = assistant_runtime
    client = sender["client"]
    async with AsyncExitStack() as cleanup:
        user, headers = await _new_assistant_user(client, sender["admin"], cleanup, uuid.uuid4().hex[:8])
        created = await client.post("/api/assistant", headers=headers, json={"name": "收信助理", "avatar": "/icons/assistant/orbit.svg"})
        assert created.status_code == 200, created.text
        recipient = {**sender, "headers": headers, "user": user, "assistant": created.json()["assistant"]}
        await submit(sender, f"ASSISTANT_MAIL_TO {user['uid']} 确认明天的会议")
        original = await _received_letter(recipient, sender, "会议确认", "ASSISTANT_MAIL_QUESTION")
        assert not (await client.get("/api/assistant/inbox", headers=sender["headers"])).json()["events"]
        await submit(recipient, f'@work:"inbox:{original} 会议确认" ASSISTANT_MAIL_REPLY 请回复发件人，时间可以。')
        answer = await _received_letter(sender, recipient, "回复会议确认", "ASSISTANT_MAIL_ANSWER")
        for account, sent_id, received_id in ((sender, original, answer), (recipient, answer, original)):
            page = await _get(account, "/api/assistant/inbox", folder="sent", inbox_id=sent_id)
            [sent] = page["events"]
            [received] = page["correspondence"]["events"]
            assert sent["inbox_id"] == sent_id and sent["mail_count"] == 2
            assert received["inbox_id"] == received_id and received["direction"] == "received"
            user_message, receipt = await _conversation(account)
            assert user_message["role"] == "user" and receipt["role"] == "assistant"
            assert receipt["content"][0]["text"] == "站内信已投递到收件箱。"


async def _received_letter(recipient, sender, title, content):
    """核对收件箱与时间线引用同一封原件，收信不创建执行输入。"""
    [event] = (await _get(recipient, "/api/assistant/inbox"))["events"]
    assert event["title"] == title and content in event["content"]
    assert event["sender"] == {key: sender["user"][key] for key in ("uid", "username")}
    assert event["input_id"] is None and event["turn_id"] is None
    timeline = await _get(recipient, f"/api/assistant/conversation/{recipient['assistant']['thread_id']}")
    [notice] = [item for item in timeline["data"] if item["type"] == "assistant_mail"]
    assert notice["inbox_id"] == event["inbox_id"] and notice["sender"]["uid"] == sender["user"]["uid"]
    assert notice["title"] == title and content in notice["excerpt"]
    assert not await recipient["db"].fetchval("SELECT EXISTS (SELECT 1 FROM agent_inputs WHERE external_id=$1)", event["inbox_id"])
    return event["inbox_id"]
