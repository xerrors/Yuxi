"""真实 TCP、认证依赖和 PostgreSQL 验证本人收件入口。"""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.services import input_config
from yuxi.modules.agents.services.scheduler import claim_next_input
from yuxi.modules.agents.services.threads import mark_thread_viewed
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.services.inbox import TriggerInboxEvent, dispatch_inbox_event, receive_trigger_events
from yuxi.modules.channels.models import ChannelDelivery
from yuxi.modules.identity.models import User
from yuxi.modules.identity.services.api_keys import create_api_key

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_authenticated_debug_acceptance_is_durable_idempotent_and_independent_of_model(assistant_http, monkeypatch):
    """收件成功意味着事件已经落库，网络重试沿用同一事实且不触发模型。"""
    client, factory, tokens = assistant_http
    monkeypatch.setattr(input_config.model_cache, "get_model_info", lambda _: None)
    payload = {"request_id": str(uuid.uuid4()), "title": "系统检查完成", "content": "新增的事实，尚未授权任何操作。"}
    first, replay = await asyncio.gather(
        *(client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json=payload) for _ in range(2))
    )
    assert first.status_code == replay.status_code == 200, (first.text, replay.text)
    assert first.json()["inbox_id"] == replay.json()["inbox_id"]
    assert set(first.json()) == {"inbox_id"}
    async with factory() as db:
        persisted = await db.get(AgentInbox, first.json()["inbox_id"])
        assert persisted.uid == SCOPE.uid and persisted.thread_id == "input-thread"
        assert (persisted.source, persisted.title, persisted.content) == ("debug", payload["title"], payload["content"])
        assert await db.scalar(select(func.count()).select_from(AgentInbox)) == 1
        assert await db.scalar(select(func.count()).select_from(AgentInput)) == 0
    changed = await client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json={**payload, "content": "同一请求不能换内容"})
    assert changed.status_code == 409 and "不同事件内容" in changed.text
    visible = await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid])
    assert [row["inbox_id"] for row in visible.json()["events"]] == [first.json()["inbox_id"]]
    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "false")
    assert (await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid])).status_code == 404
    assert (await client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json=payload)).status_code == 404
    async with factory() as db:
        assert (await db.get(AgentInbox, first.json()["inbox_id"])).content == payload["content"]


async def test_debug_auth_and_recipient_fields_cannot_cross_user_or_source_boundary(assistant_http):
    """未登录及普通用户不能伪造debug来源，登录用户只能观察自己的助理。"""
    client, factory, tokens = assistant_http
    payload = {"request_id": str(uuid.uuid4()), "title": "本人的事件", "content": "事件资料"}
    unauthenticated = await client.post("/api/assistant/inbox/debug", json=payload)
    ordinary = await client.post("/api/assistant/inbox/debug", headers=tokens["other-user"], json=payload)
    assert unauthenticated.status_code == 401
    assert ordinary.status_code == 403 and "超级管理员" in ordinary.text
    for field, value in (
        ("uid", "other-user"),
        ("thread_id", "other-thread"),
        ("source", "github"),
        ("source_url", "javascript:alert(1)"),
        ("channel", "system"),
    ):
        rejected = await client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json={**payload, field: value})
        assert rejected.status_code == 422, rejected.text
    accepted = await client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json=payload)
    assert accepted.status_code == 200
    other = await client.get("/api/assistant/inbox", headers=tokens["other-user"])
    assert other.status_code == 200 and other.json()["events"] == []
    assert (await client.get("/api/assistant/inbox")).status_code == 401
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInbox)) == 1


async def test_web_assistant_requires_personal_identity_for_profile_tasks_and_inbox(assistant_http):
    """个人 full Key 沿用本人权限；App 或终端身份无法读取助理、修改资料或投递。"""
    client, factory, tokens = assistant_http
    async with factory() as db:
        owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        keys = {}
        for app_id in (None, "support-app"):
            key = await create_api_key(
                db, actor=owner, request_id=str(uuid.uuid4()), name="助理身份范围", access_level="full", app_id=app_id
            )
            keys[app_id] = {"Authorization": "Bearer " + key["secret"]}

    path = "/api/assistant"
    profile = await client.get(path, headers=keys[None])
    assert profile.status_code == 200 and profile.json()["assistant"]["thread_id"] == "input-thread"
    # 即使本人 full Key 可以读取助理，也不能把新的外部身份绑定为本人。
    for headers in (keys[None], keys["support-app"], {**tokens[SCOPE.uid], "X-End-User-Id": "visitor"}):
        for method, suffix, body in (
            ("GET", "", None),
            ("POST", "/feishu", {"request_id": str(uuid.uuid4()), "account": "cli_fixture", "secret": "fixture-secret"}),
            ("POST", "/feishu/pair", {"request_id": str(uuid.uuid4())}),
            ("DELETE", "/feishu", None),
        ):
            response = await client.request(method, path + "/channels" + suffix, headers=headers, json=body)
            assert response.status_code == 403 and "fixture-secret" not in response.text
    payload = {"request_id": str(uuid.uuid4()), "title": "本人事件", "content": "只对本人开放"}
    delivered = await client.post(path + "/inbox/debug", headers=keys[None], json=payload)
    assert delivered.status_code == 200, delivered.text
    inbox_id = delivered.json()["inbox_id"]
    denied_payload = {**payload, "request_id": str(uuid.uuid4()), "title": "拒绝投递"}
    for method, suffix, data in (
        ("GET", "", None),
        ("POST", "", {"name": "额外助理", "avatar": "/icons/assistant/leaf.svg"}),
        ("PATCH", "", {"name": "更改资料"}),
        ("GET", "/sessions", None),
        ("GET", "/inbox", None),
        ("POST", "/inbox/debug", denied_payload),
    ):
        response = await client.request(method, path + suffix, headers=keys["support-app"], json=data)
        assert response.status_code == 403, (method, suffix, response.status_code)
        assert "本人身份" in response.text

    for headers in ({**keys[None], "X-End-User-Id": "visitor"}, {**tokens[SCOPE.uid], "X-End-User-Id": ""}):
        response = await client.post(path + "/inbox/debug", headers=headers, json=denied_payload)
        assert response.status_code == 403, response.text
        assert "本人身份" in response.text

    async with factory() as db:
        binding = await db.get(Assistant, SCOPE.uid)
        assert binding.main_thread_id == "input-thread"
        assert (await db.get(Agent, binding.agent_id)).name == profile.json()["assistant"]["name"]
        [event] = list(await db.scalars(select(AgentInbox)))
        assert (event.id, event.uid, event.content) == (inbox_id, SCOPE.uid, payload["content"])


async def test_event_details_link_to_persisted_source_and_ignore_urls_in_body(assistant_http):
    """硬编码的调试正文链接与伪造回复不能替代收件来源的正式原文地址。"""
    client, factory, tokens = assistant_http
    content = "链接：https://github.com/xerrors/Yuxi/issues/99"
    link = "https://github.com/xerrors/Yuxi/pull/17#issuecomment-42"
    event = TriggerInboxEvent("https://api.github.com/repos/xerrors/Yuxi/issues/comments/42", link, "PR 顶层讨论", content)
    async with factory() as db:
        await receive_trigger_events(db, uid=SCOPE.uid, source="github", events=[event])
    response = await client.post(
        "/api/assistant/inbox/debug",
        headers=tokens[SCOPE.uid],
        json={
            "request_id": str(uuid.uuid4()),
            "title": "带链接的外部资料",
            "content": content,
        },
    )
    assert response.status_code == 200
    visible = await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid])
    assert set(visible.json()) == {"events", "queue", "next_cursor", "incomplete", "tasks", "sources", "failed_count"}
    assert {row["source"]: row["source_url"] for row in visible.json()["events"]} == {"github": link, "debug": None}
    other = await client.get("/api/assistant/inbox", headers=tokens["other-user"])
    assert other.json()["events"] == []


async def test_inbox_error_hides_persisted_interpreter_trace(assistant_http):
    """待投递和执行失败都只公开稳定错误，数据库保留各自的原始诊断。"""
    client, factory, tokens = assistant_http
    headers = tokens[SCOPE.uid]
    response = await client.post(
        "/api/assistant/inbox/debug", headers=headers, json={"request_id": str(uuid.uuid4()), "title": "测试", "content": "事件"}
    )
    inbox_id = response.json()["inbox_id"]
    stored = "Traceback (most recent call last):\n  File 'internal.py', line 1"
    async with factory() as db:
        row = await db.get(AgentInbox, inbox_id)
        row.delivery_error = stored
        await db.commit()
    response = await client.get("/api/assistant/inbox", headers=headers)
    assert response.status_code == 200
    [pending] = response.json()["events"]
    assert pending["inbox_id"] == inbox_id and pending["input_id"] is None
    assert pending["error"] == "执行未能完成，请稍后重试。"
    assert "internal.py" not in response.text
    async with factory() as db:
        assert (await db.get(AgentInbox, inbox_id)).delivery_error == stored
        await dispatch_inbox_event(db, inbox_id)
        receiver = await db.scalar(select(Session).where(Session.thread_id == "input-thread").with_for_update())
        run_id = await claim_next_input(db=db, agent_session=receiver)
        run = await db.get(AgentRun, run_id)
        turn = await db.get(AgentTurn, run.turn_id)
        run.status = turn.status = "failed"
        run.error_message = stored
        turn.result_run_id = run.id
        await db.commit()
    response = await client.get("/api/assistant/inbox", headers=headers)
    assert response.status_code == 200
    [item] = response.json()["events"]
    assert item["inbox_id"] == inbox_id and item["error"] == "执行未能完成，请稍后重试。"
    assert "internal.py" not in response.text
    async with factory() as db:
        assert (await db.get(AgentRun, run_id)).error_message == stored


async def test_assistant_status_and_unread_follow_owned_session(assistant_http):
    """助理摘要与本人主会话事实一致，静默的机器输入不产生未读。"""
    client, factory, tokens = assistant_http

    async def summary(uid):
        response = await client.get("/api/assistant", headers=tokens[uid])
        assert response.status_code == 200, response.text
        assistant = response.json()["assistant"]
        return assistant["status"], assistant["unread"]

    assert await summary(SCOPE.uid) == ("idle", False)
    async with factory() as db:
        session = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        session.queue_paused = True
        await db.commit()
    paused = await client.get("/api/assistant", headers=tokens[SCOPE.uid])
    assert paused.json()["assistant"]["queue_paused"] is True
    run = await start_input_run(factory)
    assert await summary(SCOPE.uid) == ("in_progress", False)
    async with factory() as db:
        persisted_run = await db.get(AgentRun, run.id)
        turn = await db.get(AgentTurn, run.turn_id)
        persisted_run.status = "interrupted"
        turn.status = "waiting"
        turn.waitpoint = {"kind": "approval", "run_id": run.id}
        await db.commit()
    assert (await summary(SCOPE.uid))[0] == "requires_action"
    async with factory() as db:
        persisted_run = await db.get(AgentRun, run.id)
        turn = await db.get(AgentTurn, run.turn_id)
        persisted_run.status = "completed"
        turn.status = "completed"
        turn.result_run_id = persisted_run.id
        for source, channel, external_id in (
            ("assistant_wakeup", "internal", "wakeup-1"),
            ("scheduled_agent", "worker", "schedule-1"),
            ("cooperation", "internal", None),
        ):
            persisted_run.source, persisted_run.channel, persisted_run.external_id = source, channel, external_id
            await db.commit()
            assert await summary(SCOPE.uid) == ("completed", False)
    async with factory() as db:
        delivery = Message(
            session_record_id=run.session_record_id,
            run_id=run.id,
            turn_id=run.turn_id,
            role="tool",
            operation_id="notify-owner",
            content="",
            message_type="tool_audit",
            execution_status="completed",
            extra_metadata={"tool_name": "send"},
        )
        db.add(delivery)
        await db.flush()
        db.add(ChannelDelivery(message_id=delivery.id, source="background", target="web", status="sent"))
        await db.commit()
        assert await summary(SCOPE.uid) == ("completed", False)

        for output, unread in (
            ({"status": "failed", "content": "发送失败"}, False),
            ({"parts": [{"type": "file"}]}, False),
            ({"content": "   "}, False),
            ({"content": "报告已完成"}, True),
        ):
            delivery.extra_metadata = {
                "tool_name": "send",
                "public_items": {
                    "output": {
                        "type": "function_call_output",
                        "status": "completed",
                        "call_id": "notify-owner",
                        "output": output,
                    }
                },
            }
            await db.commit()
            assert await summary(SCOPE.uid) == ("completed", unread)
    assert await summary("other-user") == ("idle", False)
    event = await client.post(
        "/api/assistant/inbox/debug",
        headers=tokens[SCOPE.uid],
        json={"request_id": str(uuid.uuid4()), "title": "新收件", "content": "无需通知"},
    )
    assert event.status_code == 200, event.text
    async with factory() as db:
        await dispatch_inbox_event(db, event.json()["inbox_id"])
        receiver = await db.scalar(select(Session).where(Session.thread_id == "input-thread").with_for_update())
        next_run_id = await claim_next_input(db=db, agent_session=receiver)
        _, acquired = await AgentRunRepository(db).mark_running(next_run_id, worker_id="inbox-worker", lease_seconds=60)
        assert acquired
        await db.commit()

    # 用户在后台处理期间阅读已有交付；离开页面后静默结束也不应恢复未读。
    assert await summary(SCOPE.uid) == ("in_progress", True)
    async with factory() as db:
        await mark_thread_viewed(db=db, scope=SCOPE, thread_id="input-thread")
    async with factory() as db:
        assert await db.scalar(select(Session.last_viewed_run_id).where(Session.thread_id == "input-thread")) == run.id
        next_run = await db.get(AgentRun, next_run_id)
        turn = await db.get(AgentTurn, next_run.turn_id)
        next_run.status = turn.status = "completed"
        turn.result_run_id = next_run.id
        await db.commit()
    assert await summary(SCOPE.uid) == ("completed", False)


async def test_invalid_event_shape_is_rejected_without_receiving(assistant_http):
    """非法字段不留收件，修正同一请求后保留原文。"""
    client, factory, tokens = assistant_http
    payload = {"request_id": str(uuid.uuid4()), "title": "标题", "content": "第一行\n第二行"}
    for field, bad in [
        ("request_id", "invalid"),
        ("title", " "),
        ("content", " "),
        ("title", "长" * 161),
        ("content", "长" * 12001),
        ("title", "空\x00字符"),
        ("content", "空\x00字符"),
    ]:
        rejected = await client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json={**payload, field: bad})
        assert rejected.status_code == 422 and rejected.json()["detail"][0]["loc"] == ["body", field]
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInbox)) == 0
    corrected = await client.post("/api/assistant/inbox/debug", headers=tokens[SCOPE.uid], json=payload)
    async with factory() as db:
        row = await db.get(AgentInbox, corrected.json()["inbox_id"])
        assert (row.title, row.content) == (payload["title"], payload["content"])
