"""从真实 HTTP、工作文件和 PostgreSQL 核对历史收件、明确引用和直接回复。"""

import json
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from sqlalchemy import func, select

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.support.assistant_delivery import claim_inbox, paired_feishu, web_request
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.services.scheduler import claim_next_input
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.assistant.services.channels import receive_direct
from yuxi.modules.assistant.services.inbox import TriggerInboxEvent, dispatch_inbox_event, receive_trigger_events
from yuxi.modules.channels.base import DirectMessage
from yuxi.modules.channels.models import ChannelDelivery
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.shared.datetime import SHANGHAI_TZ, format_utc_datetime, utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]

_PATH = "/api/assistant/inbox"
_TIMELINE = "/api/assistant/conversation/input-thread"


async def test_personal_channel_timeline_survives_pause_queue_consume_and_unbind(assistant_http):
    """暂停时能看到本人原话，入队保留身份，消费后只出现在正式历史，解绑保留未消费来信。"""
    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    conversation = "/api/v1/agents/me/assistant/sessions/input-thread/conversation"

    async def read(path, **params):
        response = await client.get(path, headers=auth, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    baseline_run = await start_input_run(factory)
    async with factory() as db:
        await _finish_run(db, await db.get(AgentRun, baseline_run.id))
        session = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        session.queue_paused = True
        db.add(_paired_channel())
        await db.commit()
        original_inputs = await db.scalar(select(func.count(AgentInput.id)))
        original_messages = await db.scalar(select(func.count(Message.id)))
    baseline = await read(conversation)

    async with factory() as db:
        message = DirectMessage("owner", "paired", "external-message", "这是本人的私聊原文")
        await receive_direct(
            db, "conversation-channel", "listener", DirectMessage("owner", "paired", "older-unconsumed", "较早的未投递私聊")
        )
        await receive_direct(db, "conversation-channel", "listener", message)
        await receive_direct(db, "conversation-channel", "listener", message)
        await receive_direct(db, "conversation-channel", "listener", DirectMessage("other", "paired", "imposter", "非本人"))
        await receive_trigger_events(
            db, uid=SCOPE.uid, source="feishu", events=[TriggerInboxEvent("unverified", None, "普通订阅", "非私聊")]
        )
        receipt = await db.scalar(select(AgentInbox).where(AgentInbox.content == message.text))
        assert not await dispatch_inbox_event(db, receipt.id)
        inbox_id = receipt.id
        received_at = format_utc_datetime(receipt.created_at)

    recent = await read(_TIMELINE, limit=1)
    [pending] = recent["data"]
    assert pending["id"] == recent["first_id"] == recent["last_id"] == f"inbox:{inbox_id}"
    assert pending["status"] == "received" and pending["refresh"]
    assert pending["created_at"] == pending["received_at"] == received_at
    assert pending["content"] == [{"type": "input_text", "text": message.text}]
    older_page = await read(_TIMELINE, after=recent["last_id"])
    assert [item["content"][0]["text"] for item in older_page["data"] if item.get("inbox_id")] == ["较早的未投递私聊"]
    assert (await client.get(_TIMELINE, headers=tokens["other-user"])).status_code == 404
    assert (await client.get(_TIMELINE, headers=auth, params={"after": "inbox:unverified"})).status_code == 400

    assert (await client.get(_TIMELINE)).status_code in {401, 403}
    assert await read(conversation) == baseline

    async with factory() as db:
        receiver = await db.scalar(select(Session).where(Session.thread_id == "input-thread"))
        assert receiver.queue_paused and (await db.get(AgentInbox, inbox_id)).input_id is None
        assert await db.scalar(select(func.count(AgentInput.id))) == original_inputs
        assert await db.scalar(select(func.count(Message.id))) == original_messages
    web = await web_request(client, auth, key="resume-after-channel-letter", mode="steer")
    assert web.status_code == 202
    async with factory() as db:
        web_input = await db.get(AgentInput, web.json()["input_id"])
        assert web_input.status == "consumed"
        await _finish_run(db, await db.get(AgentRun, web_input.consumed_run_id))
        await db.commit()
        input_id = await dispatch_inbox_event(db, inbox_id)
        assert input_id is not None
    changed = await read(_TIMELINE, order="asc", after=pending["cursor"], refresh_ids=pending["cursor"])
    [web_item] = changed["data"]
    [pending_again] = changed["yuxi"]["refreshed"]
    assert pending_again["id"] == pending["id"] and pending_again["input_id"] == input_id
    assert pending_again["status"] == "queued" and pending_again["refresh"]

    web_page = await read(conversation, order="asc", after=baseline["first_id"])
    [web_message] = web_page["data"]
    assert web_message["content"] == web_item["content"] and web_item["input_id"] == web_input.id

    async with factory() as db:
        receiver = await db.scalar(select(Session).where(Session.thread_id == "input-thread").with_for_update())
        assert await claim_next_input(db=db, agent_session=receiver)
        await db.commit()
        await receive_direct(
            db, "conversation-channel", "listener", DirectMessage("owner", "paired", "before-unbind", "解绑前已经收到的原文")
        )
    page = await read(conversation, order="asc", after=web_page["first_id"])
    [formal] = page["data"]
    assert formal["inbox_id"] == inbox_id and formal["input_id"] == input_id
    assert formal["content"][0]["text"] == message.text
    assert formal["delivery"]["source"] == "feishu"
    assert formal["received_at"] == received_at < web_message["created_at"] < formal["created_at"]
    assert page["first_id"] == page["last_id"] == str(formal["source_message_id"])
    updates = await read(_TIMELINE, after=changed["last_id"], order="asc", refresh_ids=pending["cursor"])
    [consumed] = updates["yuxi"]["refreshed"]
    assert consumed["status"] == "consumed" and not consumed.get("refresh")
    assert consumed["source_message_id"] == formal["source_message_id"]
    assert (consumed["id"], consumed["created_at"], consumed["content"]) == (pending["id"], received_at, pending["content"])
    [last] = updates["data"]
    assert (await read(_TIMELINE, after=pending["cursor"]))["data"] == older_page["data"]
    history = (await read(_TIMELINE, order="asc"))["data"]
    assert [item["id"] for item in history] == [item["id"] for item in reversed(older_page["data"])] + [
        pending["id"],
        web_item["id"],
        last["id"],
    ]
    assert last["content"][0]["text"] == "解绑前已经收到的原文"
    assert (await client.delete("/api/assistant/channels/feishu", headers=auth)).status_code == 200
    async with factory() as db:
        assert await dispatch_inbox_event(db, last["inbox_id"]) is None
    assert await read(conversation, order="asc", after=web_page["first_id"]) == page
    assert (await read(_TIMELINE, limit=1))["data"][0]["status"] == "unbound"


async def test_timeline_publishes_completed_tool_after_intervening_letters(assistant_http):
    """工具开始时尚无公开输出。即便期间收到跨页来信，完成的交付仍应出现在增量里。"""
    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    run = await start_input_run(factory)
    start = utc_now()
    async with factory.begin() as db:
        delivery = _published(run, "long-send", "send_to_user", {"content": "已经完成"})
        published = delivery.extra_metadata
        delivery.created_at = start
        delivery.extra_metadata = {"tool_name": "send_to_user"}
        delivery.execution_status = "running"
        db.add(delivery)
        for i in range(2):
            db.add(_receipt(f"later-{i}", start + timedelta(milliseconds=i + 1), source="assistant_mail", sender_uid="other-user"))
        db.add(_receipt("no-sender", start + timedelta(milliseconds=3), source="assistant_mail"))

    recent = (await client.get(_TIMELINE, headers=auth, params={"limit": 1})).json()
    assert recent["has_more"] and recent["first_id"] == "inbox:later-1"
    finished = start + timedelta(seconds=1)
    async with factory.begin() as db:
        message = await db.get(Message, delivery.id)
        message.execution_status = "completed"
        message.finished_at = finished
        message.extra_metadata = published

    changes = await client.get(_TIMELINE, headers=auth, params={"after": recent["first_id"], "order": "asc"})
    assert changes.status_code == 200
    [item] = changes.json()["data"]
    assert item["content"] == [{"type": "output_text", "text": "已经完成"}]
    assert item["created_at"] == format_utc_datetime(finished)
    reopened = (await client.get(_TIMELINE, headers=auth, params={"limit": 2})).json()
    assert reopened["data"] == [item, recent["data"][0]]


async def test_timeline_reads_only_registered_legacy_briefings(assistant_http):
    """历史晨报须有交付记录，网页交付与公开对话一致，私聊状态可单独刷新。"""
    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    run = await start_input_run(factory)
    async with factory.begin() as db:
        fields = dict(session_record_id=run.session_record_id, run_id=run.id, turn_id=run.turn_id, role="assistant")
        db.add(Message(**fields, message_type="assistant_briefing", content="未登记晨报"))
        db.add(Message(**fields, message_type="text", content="内部文字"))
        web_briefing = Message(**fields, message_type="assistant_briefing", content="网页晨报")
        briefing = Message(**fields, message_type="assistant_briefing", content="已登记晨报")
        db.add_all([web_briefing, briefing])
        await db.flush()
        db.add(ChannelDelivery(message_id=web_briefing.id, source="background", target="web", status="sent"))
        db.add(ChannelDelivery(message_id=briefing.id, source="background", target="feishu", status="queued"))

    data = (await client.get(_TIMELINE, headers=auth)).json()["data"]
    published = [item for item in data if item.get("role") == "assistant"]
    assert [item["content"][0]["text"] for item in published] == ["已登记晨报", "网页晨报"]
    assert "delivery" not in published[1]
    public = await client.get("/api/v1/agents/me/assistant/sessions/input-thread/conversation", headers=auth)
    assert public.status_code == 200
    [web_item] = [item for item in public.json()["data"] if item["source_message_id"] == web_briefing.id]
    assert web_item.get("delivery") is None and web_item["content"] == published[1]["content"]
    assert published[0]["delivery"]["status"] == "queued" and published[0]["refresh"]
    async with factory.begin() as db:
        delivery = await db.get(ChannelDelivery, briefing.id)
        delivery.status = "failed"
    changes = await client.get(
        _TIMELINE, headers=auth, params={"order": "asc", "after": published[0]["cursor"], "refresh_ids": published[0]["cursor"]}
    )
    assert changes.status_code == 200
    [updated] = changes.json()["yuxi"]["refreshed"]
    assert updated["id"] == published[0]["id"] and updated["delivery"]["status"] == "failed" and not updated.get("refresh")


async def test_history_search_and_single_receipt_respect_owner_and_keyset_order(assistant_http):
    """按真实标题正文和上海日期筛选后稳定翻页，旧信可受权直达。"""
    client, factory, tokens = assistant_http
    mine = tokens[SCOPE.uid]
    midnight = datetime.fromisoformat("2026-12-12T00:00:00+08:00")
    async with factory() as db:
        for days in range(1, 31):
            db.add(_receipt(f"new-{days}", midnight + timedelta(days=days)))
        db.add(_receipt("old-1", midnight, title="Night Shift", source="github"))
        db.add(_receipt("old-2", midnight, content="original night shift", source="github"))
        db.add(_receipt("other-day", midnight - timedelta(microseconds=1), title="Night Shift", source="github"))
        db.add(_receipt("literal", midnight, content="手工标记 10%_done"))
        db.add(_receipt("wildcard", midnight, content="无通配符的 10xxdone"))
        other_thread = (await db.get(Assistant, "other-user")).main_thread_id
        db.add(AgentInbox(id="foreign", uid="other-user", thread_id=other_thread, source="github", title="Night Shift", content="private"))
        await db.commit()

    recent = await _read(client, mine)
    assert len(recent["events"]) == 30 and all(row["inbox_id"].startswith("new-") for row in recent["events"])
    filters = {"q": "night SHIFT", "day": "2026-12-12", "source": "github", "limit": 1}
    first = await _read(client, mine, **filters)
    assert [row["inbox_id"] for row in first["events"]] == ["old-2"]
    second = await _read(client, mine, **filters, cursor=first["next_cursor"])
    assert [row["inbox_id"] for row in second["events"]] == ["old-1"] and second["next_cursor"] is None
    direct = await _read(client, mine, inbox_id="old-2", q="不在原件中的搜索词")
    assert direct["events"][0]["content"] == "original night shift"
    literal = await _read(client, mine, q="%_done")
    assert [row["inbox_id"] for row in literal["events"]] == ["literal"]
    for params in ({"inbox_id": "foreign"}, {"inbox_id": "deleted"}):
        assert (await client.get(_PATH, params=params, headers=mine)).status_code == 404
    for params in ({"cursor": "foreign"}, {"day": "2026-02-30"}, {"day": "0001-01-01"}):
        assert (await client.get(_PATH, params=params, headers=mine)).status_code == 422


async def test_history_matches_explicit_task_references_and_only_published_replies(assistant_http):
    """原件、精确输入和同一讨论均可查到，未登记的同名工具输出不算回复。"""
    client, factory, tokens = assistant_http
    mine = tokens[SCOPE.uid]
    now = datetime.fromisoformat("2026-12-12T08:00:00+08:00")
    events = {"legacy": 22, "notified": 17, "unregistered": 17, "run-failed": 33}
    async with factory.begin() as db:
        for offset, (inbox_id, issue) in enumerate(events.items()):
            db.add(
                _receipt(
                    inbox_id,
                    now + timedelta(seconds=offset),
                    source="github",
                    source_url=f"https://github.com/Example/App/pull/{issue}#issuecomment-{offset + 1}",
                )
            )
        db.add(_receipt("delivery-failed", now, delivery_error="尚未配置助理模型"))
        db.add(
            SessionWakeup(
                id="explicit-watch",
                uid=SCOPE.uid,
                thread_id="input-thread",
                kind="github_watch",
                due_at=now,
                condition_data={"task_id": "release", "ref": "github:example/app#17", "when": "merged"},
                reason="跟进合并",
                instruction="合并后核对",
                idempotency_key="watch-fixture",
                intent_hash="watch-fixture",
            )
        )

    runs = {}
    for inbox_id in events:
        async with factory() as db:
            _, run = await claim_inbox(db, inbox_id)
            if inbox_id == "legacy":
                first = _published(run, "first", "send_to_user", {"content": "先开始、后完成"})
                first.finished_at = now + timedelta(minutes=2)
                old = _published(run, "old", "send_to_user", {"content": "历史回复"})
                old.created_at = now + timedelta(minutes=1)
                db.add_all([first, old])
            if inbox_id in {"notified", "unregistered"}:
                reply = _published(run, "reply", "send", {"parts": [{"type": "text", "text": "已通知用户"}]})
                db.add(reply)
                if inbox_id == "notified":
                    await db.flush()
                    db.add(ChannelDelivery(message_id=reply.id, source="background", target="web", status="sent"))
            await _finish_run(db, run, status="failed" if inbox_id == "run-failed" else "completed")
            runs[inbox_id] = run
            await db.commit()

    workspace = Workspace(SCOPE.uid)
    [legacy] = (await _read(client, mine, inbox_id="legacy"))["events"]
    input_id = legacy["input_id"]
    _write(
        workspace,
        "tasks/release",
        f"""---
title: 发布审查
status: waiting
owner: external
next: 等讲师确认
refs: ['github:example/app#17']
---
## 进展

- 2026-12-12 14:20 | 已请讲师确认档期。
  - 来源：inbox:delivery-failed
  - 来源：input:input-thread/{input_id}
""",
    )

    history = await _read(client, mine)
    assert history["tasks"] == [{"id": "release", "title": "发布审查"}]
    assert {source["id"] for source in history["sources"]} == {"github", "debug"}
    by_id = {row["inbox_id"]: row for row in history["events"]}
    [related] = by_id["notified"]["related"]
    assert related == {"kind": "task", "id": "release", "title": "发布审查", "status": "waiting", "owner": "external", "next": "等讲师确认"}
    assert by_id["legacy"]["related"] == by_id["unregistered"]["related"] == by_id["delivery-failed"]["related"] == [related]
    assert by_id["legacy"]["reply"] == "历史回复" and not by_id["legacy"]["followed"]
    assert by_id["notified"]["notified"] and by_id["notified"]["reply"] == "已通知用户"
    detail = await _read(client, mine, folder="inbox", inbox_id="legacy")
    reports = detail["events"][0]["reports"]
    assert [report["content"] for report in reports] == ["历史回复", "先开始、后完成"]
    assert [datetime.fromisoformat(report["created_at"]) for report in reports] == [now + timedelta(minutes=n) for n in (1, 2)]
    assert "correspondence" not in detail and "reports" not in by_id["legacy"]
    unregistered = await _read(client, mine, folder="inbox", inbox_id="unregistered")
    assert "reports" not in unregistered["events"][0]
    assert by_id["unregistered"]["subject"] == "github:example/app#17"
    assert not by_id["unregistered"]["notified"] and by_id["unregistered"]["reply"] is None
    assert by_id["run-failed"]["result_run_id"] == runs["run-failed"].id and not by_id["run-failed"]["related"]
    assert history["failed_count"] == 2 and history["incomplete"] is False
    failed = await _read(client, mine, failed=True)
    assert {row["failure_stage"] for row in failed["events"]} == {"delivery", "execution"}
    related = await _read(client, mine, task_id="release", day=now.astimezone(SHANGHAI_TZ).date().isoformat())
    assert {row["inbox_id"] for row in related["events"]} == {"legacy", "notified", "unregistered", "delivery-failed"}
    followed = await _read(client, mine, followed=True, task_id="release")
    assert {row["inbox_id"] for row in followed["events"]} == {"notified", "unregistered"}
    assert (await _read(client, mine, task_id="missing"))["events"] == []
    _write(workspace, "tasks/unreadable", "内容缺少文件头。")
    incomplete = await _read(client, mine, inbox_id="notified")
    assert incomplete["incomplete"] and incomplete["events"] == [by_id["notified"]]


async def _read(client, headers, **params):
    """通过认证后的真实 HTTP 回读收件。"""
    response = await client.get(_PATH, params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _paired_channel():
    """同一位本人已配对且监听租约有效的私聊入口。"""
    binding = paired_feishu("conversation-channel", "owner")
    binding.conversation = "paired"
    binding.lease_owner = "listener"
    binding.lease_until = utc_now() + timedelta(minutes=3)
    return binding


def _receipt(inbox_id, created_at, *, source="debug", title="新原件", content="保存的原始正文", **fields):
    """构建固定时间的已接收原件。"""
    return AgentInbox(
        id=inbox_id, uid=SCOPE.uid, thread_id="input-thread", source=source, title=title, content=content, created_at=created_at, **fields
    )


def _published(run, call_id, tool_name, output):
    """与正常轨迹相同，工具回执有精确调用身份及公开输出。"""
    return Message(
        session_record_id=run.session_record_id,
        run_id=run.id,
        turn_id=run.turn_id,
        role="tool",
        message_type="tool_audit",
        operation_id=call_id,
        execution_status="completed",
        content="",
        extra_metadata={
            "tool_name": tool_name,
            "public_items": {
                "output": {"type": "function_call_output", "status": "completed", "call_id": call_id, "output": json.dumps(output)}
            },
        },
    )


async def _finish_run(db, run, *, status="completed"):
    """设置终态归属，供详情沿实际 Turn 的 result_run_id 回读。"""
    turn = await db.get(AgentTurn, run.turn_id)
    run.status = turn.status = status
    turn.result_run_id = run.id


def _write(workspace, name, text):
    """用同一工作区入口保存真实原文件。"""
    workspace.upload_authorized_file_from_stream(f"/agents/assistant/{name}.md", BytesIO(text.encode()), max_bytes=4096)
