"""真实 HTTP 与 PostgreSQL 验证助理主聊天只返回用户可见消息。"""

import json
import uuid

import asyncpg
import pytest

from test.integration.api.helpers import create_default_agent_thread, delete_created_threads
from test.support.postgres import postgres_dsn
from yuxi.modules.identity.security import AuthUtils

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_assistant_conversation_excludes_internal_and_unpublished_messages(test_client):
    """主聊天分页只含用户消息、成功交付和新建会话；公开记录仍保留被排除的内容。"""
    suffix = uuid.uuid4().hex[:8]
    password = "routerTest123!"
    owner_uid = f"acu_{suffix}"
    other_uid = f"acu_o_{suffix}"
    password_hash = AuthUtils.hash_password(password)
    assistant_thread = ordinary_thread = None
    agent_id = department_id = None
    conn = await asyncpg.connect(postgres_dsn())
    try:
        department_id = await conn.fetchval(
            "INSERT INTO departments (name, created_at) VALUES ($1, NOW()) RETURNING id",
            f"dept_{suffix}",
        )
        headers = await _provision_login(test_client, conn, owner_uid, password, password_hash, department_id)
        other_headers = await _provision_login(test_client, conn, other_uid, password, password_hash, department_id)
        assistant_thread = await create_default_agent_thread(test_client, headers, title_prefix="assistant-conversation")
        ordinary_thread = await create_default_agent_thread(test_client, headers, title_prefix="ordinary-conversation")
        session = await conn.fetchrow("SELECT id, uid, project_id, agent_id FROM sessions WHERE thread_id=$1", assistant_thread)
        turn_id, run_id = await _insert_run(conn, assistant_thread, session["uid"], session["agent_id"], session["id"])
        _, failed_run = await _insert_run(conn, assistant_thread, session["uid"], session["agent_id"], session["id"], status="failed")
        hidden_id = await _insert_user(
            conn, assistant_thread, session, turn_id, run_id, "内部唤醒正文", "assistant_wakeup", "internal", f"wakeup-{suffix}"
        )
        await _insert_user(conn, assistant_thread, session, turn_id, run_id, "收件正文", "assistant_inbox", "debug", f"inbox-{suffix}")
        await _insert_user(
            conn, assistant_thread, session, turn_id, run_id, "触发器收件正文", "assistant_inbox", "inbox", f"trigger-{suffix}"
        )
        await _insert_user(
            conn, assistant_thread, session, turn_id, run_id, "定时后台指令", "scheduled_agent", "worker", f"schedule-{suffix}"
        )
        await conn.execute(
            "INSERT INTO messages (session_record_id, role, content, message_type, run_id, turn_id, delivery_status, created_at) "
            "VALUES ($1, 'user', '恢复正文', 'resume', $2, $3, 'complete', NOW())",
            session["id"],
            run_id,
            turn_id,
        )
        await _insert_user(conn, assistant_thread, session, turn_id, run_id, "执行者指派的后续工作", "cooperation", "internal", None)
        user_id = await _insert_user(conn, assistant_thread, session, turn_id, run_id, "请整理周报", "chat", "web", None)
        await _insert_tool(conn, session["id"], run_id, turn_id, "web_search", "search-1", {"content": "搜索结果"})
        await _insert_tool(conn, session["id"], run_id, turn_id, "send", "failed-exec", {"content": "失败交付"}, execution_status="failed")
        await _insert_tool(conn, session["id"], run_id, turn_id, "send", "failed-status", {"status": "failed", "content": "业务失败"})
        await _insert_tool(conn, session["id"], run_id, turn_id, "create_session", "blank-session", {"session_id": " ", "name": "空会话"})
        await _insert_tool(
            conn,
            session["id"],
            run_id,
            turn_id,
            "send",
            "bad-parts",
            {"parts": [{"type": "text", "text": "这段不该出现"}, {"type": "file"}]},
        )
        for index, url in enumerate(("https://[invalid", "https://assets%20cdn.example/a.png", "https://charts.2026/a.png")):
            await _insert_tool(
                conn,
                session["id"],
                run_id,
                turn_id,
                "send",
                f"bad-media-url-{index}",
                {"parts": [{"type": "image", "name": "损坏的媒体地址", "url": url}]},
            )
        await _insert_tool(
            conn,
            session["id"],
            run_id,
            turn_id,
            "send",
            "bad-part-type",
            {"parts": [{"type": []}]},
        )
        await _insert_tool(
            conn,
            session["id"],
            run_id,
            turn_id,
            "send",
            "overflow-media-size",
            {"parts": [{"type": "file", "path": "/home/user/workspace/a", "name": "a", "mime_type": "text/plain", "size": 10**400}]},
        )
        await _insert_tool(conn, session["id"], run_id, turn_id, "send", "unregistered", {"content": "缺发件登记"}, registered=False)
        await _insert_assistant_text(conn, session["id"], run_id, turn_id, "未发布正文")
        unnamed_id = await _insert_tool(conn, session["id"], run_id, turn_id, "create_session", "unnamed", {"session_id": "legacy-child"})
        legacy_id = await _insert_tool(conn, session["id"], run_id, turn_id, "send_to_user", "historical", {"content": "历史交付"})
        await _insert_tool(
            conn,
            session["id"],
            run_id,
            turn_id,
            "create_session",
            "created-session",
            {"session_id": "child-session", "name": "整理任务"},
        )
        media = {"type": "image", "name": "附件", "url": "https://media.example.org/photo.png"}
        parts_id = await _insert_tool(
            conn,
            session["id"],
            run_id,
            turn_id,
            "send",
            "delivery",
            {"parts": [{"type": "text", "text": "第一段"}, media, {"type": "text", "text": "第二段"}]},
        )
        agent_id = await conn.fetchval(
            "INSERT INTO agents (slug, backend_id, name, pics, config_json, share_config, visibility, is_builtin, is_default, created_by) "
            "VALUES ($1, 'Assistant', '对话读取助理', '[]'::json, '{}'::json, '{\"version\": 2}'::jsonb, 'private', false, false, $2) "
            "RETURNING id",
            f"assistant-conv-{suffix}",
            session["uid"],
        )
        await conn.execute(
            "INSERT INTO assistants (uid, agent_id, project_id, main_thread_id) VALUES ($1, $2, $3, $4)",
            session["uid"],
            agent_id,
            session["project_id"],
            assistant_thread,
        )

        slug = f"assistant-conv-{suffix}"
        await conn.execute("UPDATE sessions SET agent_id=$1 WHERE thread_id IN ($2,$3)", slug, assistant_thread, ordinary_thread)
        sessions_path = "/api/v1/agents/sessions"
        listed = await test_client.get(sessions_path, headers=headers, params={"agent_id": slug, "limit": 1})
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()["data"]] == [ordinary_thread]
        assert listed.json()["has_more"] is False
        searched = await test_client.get(f"{sessions_path}/search", headers=headers, params={"q": "conversation", "agent_id": slug})
        assert searched.status_code == 200, searched.text
        assert [item["session"]["id"] for item in searched.json()["items"]] == [ordinary_thread]
        detail = await test_client.get(f"{sessions_path}/{ordinary_thread}", headers=headers)
        assert detail.status_code == 200 and detail.json()["id"] == ordinary_thread
        denied = await test_client.get(f"{sessions_path}/{ordinary_thread}", headers=other_headers)
        assert denied.status_code == 404

        assistant_sessions_path = "/api/v1/agents/me/assistant/sessions"
        base = f"{assistant_sessions_path}/{assistant_thread}/conversation"
        page = await test_client.get(base, headers=headers)
        assert page.status_code == 200, page.text
        body = page.json()
        assert _texts(body) == ["第一段", "第二段", "整理任务", "历史交付", "", "请整理周报"]
        assert [item["type"] for item in body["data"]] == [
            "message",
            "message",
            "message",
            "created_session",
            "message",
            "created_session",
            "message",
        ]
        named, unnamed = [item for item in body["data"] if item["type"] == "created_session"]
        assert named["session"] == {"id": "child-session", "name": "整理任务"}
        assert unnamed["id"] == f"{unnamed_id}:session:unnamed"
        assert unnamed["session"] == {"id": "legacy-child", "name": ""}
        user = next(item for item in body["data"] if item.get("role") == "user")
        assert user["id"] == f"input_{user_id}"
        assert {item["source_message_id"] for item in body["data"] if item.get("role") == "assistant"} == {parts_id, legacy_id}
        assert failed_run in {run["id"] for run in body["yuxi"]["runs"]}
        assert next(run["status"] for run in body["yuxi"]["runs"] if run["id"] == failed_run) == "failed"
        leaked = (
            "内部唤醒正文 收件正文 触发器收件正文 定时后台指令 执行者指派的后续工作 恢复正文 "
            "失败交付 业务失败 搜索结果 这段不该出现 未发布正文 空会话"
        )
        assert all(token not in page.text for token in leaked.split())

        newest = await test_client.get(base, headers=headers, params={"limit": 1})
        assert newest.status_code == 200, newest.text
        newest_body = newest.json()
        assert newest_body["has_more"] is True
        assert newest_body["first_id"] == newest_body["last_id"] == str(parts_id)
        assert _texts(newest_body) == ["第一段", "第二段"]
        assert newest_body["data"][1]["parts"] == [media]
        assert [item["source_index"] for item in newest_body["data"]] == [0, 1, 2]
        earlier = await test_client.get(base, headers=headers, params={"limit": 1, "after": newest_body["last_id"]})
        assert earlier.status_code == 200, earlier.text
        assert _texts(earlier.json()) == ["整理任务"]

        foreign = await test_client.get(base, headers=headers, params={"after": str(hidden_id)})
        assert foreign.status_code == 400 and "助理消息" in foreign.json()["detail"]
        for after in ("not-a-message", "2147483648", "-2147483649"):
            invalid = await test_client.get(base, headers=headers, params={"after": after})
            assert invalid.status_code == 400 and "助理消息" in invalid.json()["detail"]

        ordinary = await test_client.get(f"{assistant_sessions_path}/{ordinary_thread}/conversation", headers=headers)
        assert ordinary.status_code == 404 and ordinary.json()["detail"] == "助理主会话不存在"
        other_user = await test_client.get(base, headers=other_headers)
        assert other_user.status_code == 404 and other_user.json()["detail"] == "助理主会话不存在"

        items = await test_client.get(f"/api/v1/agents/sessions/{assistant_thread}/items", headers=headers, params={"limit": 100})
        assert items.status_code == 200, items.text
        for token in ("内部唤醒正文", "收件正文", "定时后台指令", "执行者指派的后续工作", "搜索结果", "未发布正文"):
            assert token in items.text

        # 最后一条气泡之后只有后台终态；同时间窗的普通会话失败不能进入助理增量。
        _, background_run = await _insert_run(conn, assistant_thread, session["uid"], session["agent_id"], session["id"], status="failed")
        _, cancelled_run = await _insert_run(conn, assistant_thread, session["uid"], session["agent_id"], session["id"], status="cancelled")
        other_session = await conn.fetchrow("SELECT id, agent_id FROM sessions WHERE thread_id=$1", ordinary_thread)
        await _insert_run(conn, ordinary_thread, owner_uid, other_session["agent_id"], other_session["id"], status="failed")
        delta = await test_client.get(base, headers=headers, params={"after": str(parts_id), "order": "asc"})
        assert delta.status_code == 200, delta.text
        delta_page = delta.json()
        assert delta_page["data"] == [] and delta_page["has_more"] is False
        assert {run["id"]: run["status"] for run in delta_page["yuxi"]["runs"]} == {background_run: "failed", cancelled_run: "cancelled"}
        exhausted = await test_client.get(base, headers=headers, params={"after": str(user_id), "order": "desc"})
        assert exhausted.status_code == 200, exhausted.text
        assert exhausted.json()["data"] == [] and exhausted.json()["yuxi"]["runs"] == []

        # 整页可见失败不占独立终态提示的名额。
        visible_runs = set()
        async with conn.transaction():
            for _ in range(100):
                turn, run = await _insert_run(conn, assistant_thread, session["uid"], session["agent_id"], session["id"], status="failed")
                await _insert_user(conn, assistant_thread, session, turn, run, "用户请求", "chat", "web", None)
                visible_runs.add(run)
        full = await test_client.get(base, headers=headers, params={"after": str(parts_id), "order": "asc", "limit": 100})
        assert full.status_code == 200, full.text
        full_page = full.json()
        assert full_page["has_more"] is False
        assert {item["run_id"] for item in full_page["data"]} == visible_runs
        assert {run["id"] for run in full_page["yuxi"]["runs"]} == visible_runs | {background_run, cancelled_run}

        for status in ("failed", "cancelled"):
            async with conn.transaction():
                turn, run = await _insert_run(conn, assistant_thread, owner_uid, session["agent_id"], session["id"], status="running")
                await conn.execute("UPDATE agent_turns SET current_run_id=$2 WHERE id=$1", turn, run)
                await conn.execute(
                    "UPDATE agent_runs SET worker_id='conversation-test', lease_expires_at=now() + interval '1 hour' WHERE id=$1", run
                )
            await _insert_tool(conn, session["id"], run, turn, "send", f"progress-{status}", {"content": "工作进行中"})
            progress = await test_client.get(base, headers=headers, params={"limit": 1})
            # 终态在客户端已读取进度后才提交，此后没有新增气泡。
            async with conn.transaction():
                await conn.execute(
                    "UPDATE agent_runs SET status=$2, finished_at=now(), worker_id=NULL, lease_expires_at=NULL WHERE id=$1", run, status
                )
                await conn.execute("UPDATE agent_turns SET status=$2, result_run_id=$3, finished_at=now() WHERE id=$1", turn, status, run)
            assert progress.status_code == 200, progress.text
            assert _texts(progress.json()) == ["工作进行中"]
            assert [(item["id"], item["status"]) for item in progress.json()["yuxi"]["runs"]] == [(run, "running")]
            delta = await test_client.get(base, headers=headers, params={"order": "asc", "after": progress.json()["last_id"]})
            assert delta.status_code == 200, delta.text
            assert delta.json()["data"] == []
            assert [(item["id"], item["status"]) for item in delta.json()["yuxi"]["runs"]] == [(run, status)]
    finally:
        try:
            if assistant_thread:
                await conn.execute("DELETE FROM assistants WHERE main_thread_id=$1", assistant_thread)
            if agent_id is not None:
                await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
        finally:
            await conn.close()
            await delete_created_threads(assistant_thread, ordinary_thread)
            cleanup = await asyncpg.connect(postgres_dsn())
            try:
                await _delete_users(cleanup, [owner_uid, other_uid], department_id)
            finally:
                await cleanup.close()


async def _provision_login(test_client, conn, uid: str, password: str, password_hash: str, department_id: int) -> dict[str, str]:
    """写入已绑定部门的普通用户，并换取产品 JWT。"""
    await conn.execute(
        "INSERT INTO users (username, uid, password_hash, role, user_kind, department_id, login_failed_count, is_deleted) "
        "VALUES ($1, $1, $2, 'user', 'human', $3, 0, 0)",
        uid,
        password_hash,
        department_id,
    )
    login = await test_client.post("/api/auth/token", data={"username": uid, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _delete_users(conn, uids: list[str], department_id: int | None) -> None:
    """删除测试用户、个人配置和本次新建的部门。"""
    await conn.execute("DELETE FROM user_config WHERE uid = ANY($1::text[])", uids)
    await conn.execute("DELETE FROM agent_envs WHERE uid = ANY($1::text[])", uids)
    await conn.execute("DELETE FROM api_keys WHERE user_id IN (SELECT id FROM users WHERE uid = ANY($1::text[]))", uids)
    await conn.execute("DELETE FROM users WHERE uid = ANY($1::text[])", uids)
    if department_id is not None:
        await conn.execute("DELETE FROM departments WHERE id=$1", department_id)


async def _insert_run(conn, thread_id: str, uid: str, agent_slug: str, session_id: int, status: str = "completed"):
    """插入指定状态的 Turn 和 Run，供消息外键使用。"""
    turn_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO agent_turns (id, thread_id, uid, status, created_at) VALUES ($1, $2, $3, $4, NOW())",
        turn_id,
        thread_id,
        uid,
        status,
    )
    await conn.execute(
        "INSERT INTO agent_runs (id, thread_id, runtime_scope_id, agent_slug, uid, turn_id, status, run_type, source, channel, "
        "input_payload, token_usage, origin_metadata, session_record_id, created_at) "
        "VALUES ($1, $2, $2, $3, $4, $5, $6, 'chat', 'web', 'web', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, $7, NOW())",
        run_id,
        thread_id,
        agent_slug,
        uid,
        turn_id,
        status,
        session_id,
    )
    return turn_id, run_id


async def _insert_user(
    conn, thread_id: str, session, turn_id: str, run_id: str, text: str, source: str, channel: str, external_id: str | None
):
    """插入已消费输入及其用户消息。"""
    input_id = str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO agent_inputs (id, thread_id, uid, agent_slug, kind, status, turn_id, consumed_run_id, messages, "
        "attachment_file_ids, input_payload, origin_metadata, source, channel, external_id, created_at, consumed_at) "
        "VALUES ($1, $2, $3, $4, 'follow_up', 'consumed', $5, $6, $7::jsonb, '[]'::jsonb, '{}'::jsonb, '{}'::jsonb, "
        "$8, $9, $10, NOW(), NOW())",
        input_id,
        thread_id,
        session["uid"],
        session["agent_id"],
        turn_id,
        run_id,
        json.dumps([{"role": "user", "content": text}]),
        source,
        channel,
        external_id,
    )
    return await conn.fetchval(
        "INSERT INTO messages (session_record_id, role, content, message_type, run_id, turn_id, source_input_id, "
        "input_position, received_at, delivery_status, created_at) "
        "VALUES ($1, 'user', $2, 'text', $3, $4, $5, 0, NOW(), 'complete', NOW()) RETURNING id",
        session["id"],
        text,
        run_id,
        turn_id,
        input_id,
    )


async def _insert_tool(
    conn,
    session_id: int,
    run_id: str,
    turn_id: str,
    name: str,
    call_id: str,
    output: dict,
    execution_status: str = "completed",
    *,
    registered: bool = True,
):
    """插入一条工具审计；只有完成且已发布的发送或创建会话能进入对话。"""
    metadata = {
        "tool_name": name,
        "public_items": {
            "output": {
                "id": f"fc_{call_id}",
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(output, ensure_ascii=False),
                "status": "completed",
                "turn_id": turn_id,
                "yuxi": {"output_index": 0, "run_id": run_id},
            }
        },
    }
    message_id = await conn.fetchval(
        "INSERT INTO messages (session_record_id, role, content, message_type, execution_status, operation_id, "
        "run_id, turn_id, extra_metadata, delivery_status, created_at) "
        "VALUES ($1, 'tool', '', 'tool_audit', $2, $3, $4, $5, $6::json, 'complete', NOW()) RETURNING id",
        session_id,
        execution_status,
        call_id,
        run_id,
        turn_id,
        json.dumps(metadata),
    )
    if name == "send" and registered:
        await conn.execute(
            "INSERT INTO channel_deliveries (message_id, source, target, status) VALUES ($1, 'web', 'web', 'sent')", message_id
        )
    return message_id


async def _insert_assistant_text(conn, session_id: int, run_id: str, turn_id: str, text: str) -> None:
    """插入公开助手正文。它属于完整轨迹，不属于主聊天。"""
    message_id = await conn.fetchval(
        "INSERT INTO messages (session_record_id, role, content, run_id, turn_id, delivery_status, created_at) "
        "VALUES ($1, 'assistant', $2, $3, $4, 'complete', NOW()) RETURNING id",
        session_id,
        text,
        run_id,
        turn_id,
    )
    await conn.execute(
        "UPDATE messages SET extra_metadata=$2::json WHERE id=$1",
        message_id,
        json.dumps(
            {
                "public_items": {
                    "message": {
                        "id": f"item_{message_id}",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                        "status": "completed",
                        "phase": "commentary",
                        "turn_id": turn_id,
                        "yuxi": {"run_id": run_id, "message_id": message_id, "output_index": 0},
                    }
                }
            }
        ),
    )


def _texts(page: dict) -> list[str]:
    """收集对话气泡中的用户文字、交付文字和新建会话名称。"""
    found = []
    for item in page["data"]:
        if item["type"] == "created_session":
            found.append(item["session"]["name"])
            continue
        found.extend(part["text"] for part in item["content"] if part["type"] in {"input_text", "output_text"})
    return found
