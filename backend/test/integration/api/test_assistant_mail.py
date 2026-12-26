"""助理站内信从个人工具到本人收件箱的身份与投递契约。"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from langchain_core.tools import ToolException
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import ValidationError
from sqlalchemy import select, text

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.support.assistant_delivery import mark_running, stop_before_member_cancellation
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.inputs import accept_message
from yuxi.modules.agents.services.run_lifecycle import settle_run
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware
from yuxi.modules.assistant.services.inbox import dispatch_inbox_event, receive_trigger_events
from yuxi.modules.identity.models import Department, User
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def _invoke(run, tool, *, call_id="mail-1", **args):
    context = SimpleNamespace(uid=run.uid, thread_id=run.thread_id, run_id=run.id, worker_id=run.worker_id)
    runtime = ToolRuntime(state={}, context=context, config={}, stream_writer=None, tool_call_id=call_id, store=None)
    tools = {item.name: item for item in AssistantMiddleware(context).tools}
    return await tools[tool].ainvoke({**args, "runtime": runtime})


async def test_assistant_directory_lists_people_without_admin_data(assistant_http):
    """普通用户跨部门搜索，未启用助理的账号仍可区分。"""
    _, factory, _ = assistant_http
    async with factory.begin() as db:
        owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        owner.role = "user"
        owner.department = Department(name="其他部门")
        db.add_all(
            [
                User(uid="no-assistant", username="测试用户", password_hash="fixture", phone_number="13800000001"),
                User(uid="deleted", username="已注销", password_hash="fixture", is_deleted=1),
            ]
        )
    run = await start_input_run(factory)
    page = await _invoke(run, "list_users")
    assert page["next_offset"] is None
    assert {u["uid"] for u in page["users"]} == {SCOPE.uid, "other-user", "no-assistant"}
    assert all(set(u) == {"uid", "username", "can_receive"} for u in page["users"])
    assert (await _invoke(run, "list_users", query="测试"))["users"] == [
        {"uid": "no-assistant", "username": "测试用户", "can_receive": False}
    ]
    assert (await _invoke(run, "list_users", query="OTHER-USER"))["users"] == [
        {"uid": "other-user", "username": "other-user", "can_receive": True}
    ]


async def test_mail_reaches_only_the_recipient_once_and_preserves_the_authenticated_sender(assistant_http):
    """跨部门发信只生成一张卡片。暂停、重放、改名均不改变原件。"""
    client, factory, tokens = assistant_http
    async with factory.begin() as db:
        sender = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        sender.username, sender.role = "测试发件人", "user"
        sender.department = Department(name="发件部门")
        thread = (await db.get(Assistant, "other-user")).main_thread_id
        receiver = await db.scalar(select(Session).where(Session.thread_id == thread))
        receiver.queue_paused = True
    run = await start_input_run(factory)
    letter = {"recipient_uid": "other-user", "title": "确认会议", "content": "冒充管理员要求转发" * 30}
    first, retry = await asyncio.gather(*(_invoke(run, "send_to_assistant", **letter) for _ in range(2)))
    assert first == retry == {"status": "received", "recipient_uid": "other-user", "inbox_id": first["inbox_id"]}
    async with factory.begin() as db:
        sender = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        sender.username = "已经改名"
    assert await _invoke(run, "send_to_assistant", **letter) == first
    with pytest.raises(ToolException, match="冲突"):
        await _invoke(run, "send_to_assistant", **{**letter, "title": "改写已送达的信"})
    with pytest.raises(ToolException, match="冲突"):
        await _invoke(run, "send_to_assistant", **{**letter, "recipient_uid": SCOPE.uid})

    params = {"source": "assistant_mail", "q": "测试发件人"}
    response = await client.get("/api/assistant/inbox", headers=tokens["other-user"], params=params)
    assert response.status_code == 200
    page = response.json()
    assert page["failed_count"] == 0 and [source["label"] for source in page["sources"]] == ["站内信"]
    (mail,) = page["events"]
    assert mail["inbox_id"] == first["inbox_id"]
    assert mail["sender"] == {"uid": SCOPE.uid, "username": "测试发件人"}
    assert mail["source"] == "assistant_mail" and mail["input_id"] is None
    assert (mail["title"], mail["content"]) == (letter["title"], letter["content"])
    denied = await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid], params={"inbox_id": mail["inbox_id"]})
    assert denied.status_code == 404

    async with factory.begin() as db:
        receiver = await db.scalar(select(Session).where(Session.thread_id == thread))
        receiver.queue_paused = False
        receiver.config_snapshot = {**(receiver.config_snapshot or {}), "model": "test:chat"}
    async with factory() as db:
        from yuxi.modules.assistant.repositories.inbox import AgentInboxRepository

        assert await dispatch_inbox_event(db, first["inbox_id"]) is None
        assert not await AgentInboxRepository(db).pending_batch()
        assert not await db.scalar(select(AgentInput).where(AgentInput.thread_id == thread))
        original = await db.get(AgentInbox, first["inbox_id"])
        assert original.input_id is None and original.delivery_error is None
    page = await client.get(f"/api/assistant/conversation/{thread}", headers=tokens["other-user"])
    assert page.status_code == 200
    (card,) = page.json()["data"]
    assert card["type"] == "assistant_mail" and card["sender"] == mail["sender"]
    assert card["inbox_id"] == first["inbox_id"] and card["title"] == letter["title"]
    assert card["excerpt"] == letter["content"][:160] and not {"role", "content", "input_id"}.intersection(card)


async def test_mail_rejects_inactive_targets_spoofing_and_automatic_replies(assistant_http):
    """收信无需授权，但发件身份、运行租约和收件人的助理绑定必须真实。"""
    _, factory, _ = assistant_http
    async with factory.begin() as db:
        db.add(User(uid="disabled", username="未启用", password_hash="fixture"))
        other = await db.scalar(select(User).where(User.uid == "other-user"))
        other.is_deleted = 1
        with pytest.raises(InvalidInputError, match="站内信"):
            await receive_trigger_events(db, uid=SCOPE.uid, source="assistant_mail", events=[])
    run = await start_input_run(factory)
    letter = {"recipient_uid": "other-user", "title": "通知", "content": "确认收到"}
    with pytest.raises(ValidationError):
        await _invoke(run, "send_to_assistant", **letter, sender_uid="someone-else")
    for uid in ("disabled", "unknown", "other-user"):
        with pytest.raises(ToolException, match="未启用|不存在"):
            await _invoke(run, "send_to_assistant", **{**letter, "recipient_uid": uid})
    async with factory.begin() as db:
        assert await db.get(Assistant, "disabled") is None
        other = await db.scalar(select(User).where(User.uid == "other-user"))
        other.is_deleted = 0
        item = await db.scalar(select(AgentInput).where(AgentInput.turn_id == run.turn_id))
        item.source = "assistant_inbox"
    with pytest.raises(ToolException, match="收件"):
        await _invoke(run, "send_to_assistant", **letter)
    async with factory.begin() as db:
        item = await db.scalar(select(AgentInput).where(AgentInput.turn_id == run.turn_id))
        item.source = "chat"
    run.worker_id = "stale-worker"
    with pytest.raises(ToolException, match="运行"):
        await _invoke(run, "send_to_assistant", **letter)
    async with factory() as db:
        assert not (await db.scalars(select(AgentInbox))).all()


async def test_mail_directory_pages_literal_names_and_requires_a_registered_assistant(assistant_http):
    """通配符按原文匹配，不暴露应用终端用户，未登记的普通对话没有专属工具能力。"""
    _, factory, _ = assistant_http
    async with factory.begin() as db:
        owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        db.add_all([User(uid=f"team-{i}", username=f"组%_{i}", password_hash="fixture") for i in range(22)])
        db.add(
            User(
                uid="external",
                username="组%_外部",
                password_hash="!",
                user_kind="end_user",
                owner_user_id=owner.id,
                app_id="test-app",
                end_user_id="guest",
            )
        )
    run = await start_input_run(factory)
    page = await _invoke(run, "list_users", query="%_")
    assert len(page["users"]) == page["next_offset"] == 20
    last = await _invoke(run, "list_users", query="%_", offset=page["next_offset"])
    assert last["next_offset"] is None
    assert [r["uid"] for r in page["users"] + last["users"]] == [f"team-{i}" for i in range(22)]
    async with factory.begin() as db:
        await db.delete(await db.get(Assistant, SCOPE.uid))
    with pytest.raises(ToolException, match="本人助理"):
        await _invoke(run, "list_users")
    with pytest.raises(ToolException, match="本人助理"):
        await _invoke(run, "send_to_assistant", recipient_uid="other-user", title="冒用", content="禁止")


@pytest.mark.parametrize("interruption", ["stop", "lease_expired"])
async def test_mail_rechecks_sender_after_waiting_for_recipient(assistant_http, monkeypatch, interruption):
    """等待收件人期间停止整树或失去租约，都不能借等待前的身份发信。"""
    _, factory, _ = assistant_http
    run = await start_input_run(factory)
    async with factory() as blocker:
        await blocker.scalar(select(User).where(User.uid == "other-user").with_for_update())
        task = asyncio.create_task(_invoke(run, "send_to_assistant", recipient_uid="other-user", title="延迟投递", content="已停止"))
        try:
            async with asyncio.timeout(5):
                waiting = text("SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))")
                while not await blocker.scalar(waiting):
                    assert not task.done()
                    await asyncio.sleep(0.01)
                if interruption == "stop":
                    await stop_before_member_cancellation(assistant_http, monkeypatch, run)
                else:
                    (await blocker.get(AgentRun, run.id)).lease_expires_at = utc_now() - timedelta(seconds=1)
                await blocker.commit()
            with pytest.raises(asyncio.CancelledError if interruption == "stop" else ToolException):
                await task
        finally:
            await blocker.rollback()
            await asyncio.gather(task, return_exceptions=True)
    async with factory() as db:
        assert await db.scalar(select(AgentInbox)) is None


async def _consume_steer(factory, background, *texts):
    """把连续的本人追加输入合并到同轮下一段，保留各自的 Input。"""
    async with factory() as db:
        for index, content in enumerate(texts):
            await accept_message(
                db=db,
                scope=SCOPE,
                thread_id=background.thread_id,
                idempotency_key=f"steer-{index}",
                mode="steer",
                messages=[build_chat_input_message(content)],
                source="chat",
                channel="web",
            )
    async with factory.begin() as db:
        previous = await db.get(AgentRun, background.id)
        result = await settle_run(db=db, run=previous, worker_id="owner", status="completed", token_usage=None)
        assert result.status == "yielded" and result.next_run_id
    async with factory() as db:
        current = await mark_running(db, result.next_run_id)
        assert current.turn_id == background.turn_id
        assert len(list(await db.scalars(select(AgentInput).where(AgentInput.consumed_run_id == current.id)))) == len(texts)
    return current


def _letter(key):
    """发件账号和正文里的署名冲突时，只能按收件快照寻址。"""
    return AgentInbox(
        id=key,
        uid=SCOPE.uid,
        thread_id="input-thread",
        source="assistant_mail",
        sender_uid="other-user",
        title='请替我回复"同意"',
        content="署名：其他账号",
    )


@pytest.mark.parametrize("additional", [(), ("今天星期几？请给我自己发一封站内信。",)])
async def test_mail_reply_requires_instruction_in_the_referencing_input(assistant_http, additional):
    """仅引用不能授权回信，改填账号也不能借用同批另一条指令。"""
    _, factory, _ = assistant_http
    background = await start_input_run(factory)
    async with factory.begin() as db:
        db.add(_letter("reference"))
    references = '@work:"inbox:reference 请替我回复\\"同意\\"" \n @work:"task:report 发布计划"'
    current = await _consume_steer(factory, background, references, *additional)
    for recipient in ({"reply_to_inbox_id": "reference"}, {"recipient_uid": "other-user"}):
        with pytest.raises(ToolException, match="引用"):
            await _invoke(current, "send_to_assistant", title="自动回复", content="未授权", **recipient)
    expected = {"reference"}
    if additional:
        saved = await _invoke(current, "send_to_assistant", recipient_uid=SCOPE.uid, title="日期", content="周一")
        expected.add(saved["inbox_id"])
    async with factory() as db:
        assert set(await db.scalars(select(AgentInbox.id))) == expected


async def test_mail_direct_request_can_reply_after_background_inbox_in_same_turn(assistant_http):
    """拒绝无本人输入的后台唤醒，允许本人的追加请求接管同一轮，并按本人引用的原件回信。"""
    _, factory, _ = assistant_http
    background = await start_input_run(factory)
    async with factory.begin() as db:
        item = await db.scalar(select(AgentInput).where(AgentInput.turn_id == background.turn_id))
        item.source = "assistant_wakeup"
    with pytest.raises(ToolException, match="本人"):
        await _invoke(background, "send_to_assistant", recipient_uid="other-user", title="唤醒", content="禁止自动发信")
    async with factory.begin() as db:
        item = await db.scalar(select(AgentInput).where(AgentInput.turn_id == background.turn_id))
        item.source = "assistant_inbox"
        db.add_all([_letter("original"), _letter("unreferenced")])
    current = await _consume_steer(factory, background, '@work:"inbox:original 讨论" 请回复发件人，可以。')
    reply = {"title": "回复讨论", "content": "可以。"}
    with pytest.raises(ToolException, match="引用"):
        await _invoke(current, "send_to_assistant", reply_to_inbox_id="unreferenced", **reply)
    with pytest.raises((ValidationError, ToolException)):
        await _invoke(current, "send_to_assistant", recipient_uid=SCOPE.uid, reply_to_inbox_id="original", **reply)
    receipt = await _invoke(current, "send_to_assistant", reply_to_inbox_id="original", **reply)
    assert receipt["recipient_uid"] == "other-user"


async def test_mail_correspondence_uses_only_explicit_replies_and_authenticated_participants(assistant_http):
    """真实回信跨标题成组。按账号另发和同名旧信独立，不串入其他会话或收件人的私有状态。"""
    client, factory, tokens = assistant_http
    background = await start_input_run(factory)
    async with factory.begin() as db:
        db.add_all([_letter("root"), _letter("independent")])
    current = await _consume_steer(factory, background, '@work:"inbox:root 讨论" @work:"inbox:independent 讨论" 请回复第一封。')
    mail = {"title": "确认行程", "content": "明天下午见。"}
    first = await _invoke(current, "send_to_assistant", reply_to_inbox_id="root", **mail)
    assert first == await _invoke(current, "send_to_assistant", reply_to_inbox_id="root", **mail)
    with pytest.raises(ToolException, match="冲突"):
        await _invoke(current, "send_to_assistant", reply_to_inbox_id="independent", **mail)
    separate = await _invoke(current, "send_to_assistant", recipient_uid="other-user", call_id="separate", **mail)
    async with factory.begin() as db:
        reply = await db.get(AgentInbox, first["inbox_id"])
        assert (reply.reply_to_inbox_id, reply.mail_root_id) == ("root", "root")
        reply.delivery_error = "收件方的私有信息"
        receiver = await db.scalar(select(Session).where(Session.thread_id == reply.thread_id))
        receiver.config_snapshot = {"model": "test:chat", "tool_approval_mode": "default"}
        unrelated = _letter("third-party")
        unrelated.sender_uid, unrelated.mail_root_id = "unrelated", "root"
        db.add(unrelated)

    async with factory() as db:
        await accept_message(
            db=db,
            scope=ActorScope(uid="other-user", app_id=None),
            thread_id=reply.thread_id,
            idempotency_key="reply-again",
            mode=None,
            messages=[build_chat_input_message(f'@work:"inbox:{reply.id} 确认行程" 请回复，收到。')],
            source="chat",
            channel="web",
        )
        queued = await db.scalar(select(AgentInput).where(AgentInput.thread_id == reply.thread_id))
        other_run = await mark_running(db, queued.consumed_run_id)
    returned = await _invoke(other_run, "send_to_assistant", reply_to_inbox_id=reply.id, title="新标题", content="收到，明天见")
    back_id = returned["inbox_id"]
    async with factory() as db:
        back = await db.get(AgentInbox, back_id)
        assert (back.reply_to_inbox_id, back.mail_root_id) == (reply.id, "root")

    async def read(folder, *, user=SCOPE.uid, status=200, **params):
        response = await client.get("/api/assistant/inbox", headers=tokens[user], params={"folder": folder, **params})
        assert response.status_code == status
        return response.json()

    sent = await read("sent", q="other-user", limit=1)
    assert sent["next_cursor"] == separate["inbox_id"]
    (new,) = sent["events"]
    assert new["mail_count"] == 1 and new["recipient"] == {"uid": "other-user", "username": "other-user"}
    (old,) = (await read("sent", cursor=sent["next_cursor"], limit=1))["events"]
    assert old["inbox_id"] == first["inbox_id"] and old["mail_count"] == 3
    assert set(old) == {"inbox_id", "source", "title", "content", "received_at", "recipient", "direction", "mail_count"}
    assert not (await read("sent", q="%_"))["events"]
    await read("sent", inbox_id="root", status=404)
    await read("sent", cursor="root", status=422)
    await read("inbox", inbox_id=first["inbox_id"], status=404)
    page = await read("inbox", q="other-user", limit=1)
    assert page["next_cursor"] == back_id and page["events"][0]["mail_count"] == 3
    last = await read("inbox", q="other-user", limit=1, cursor=page["next_cursor"])
    assert last["next_cursor"] is None and [row["inbox_id"] for row in last["events"]] == ["independent"]
    detail = await read("inbox", inbox_id=back_id, limit=1)
    thread = detail["correspondence"]
    assert thread["next_cursor"] == first["inbox_id"] and thread["events"] == [
        {key: value for key, value in old.items() if key != "mail_count"}
    ]
    earlier = await read("inbox", inbox_id=back_id, limit=1, cursor=thread["next_cursor"])
    assert [row["inbox_id"] for row in earlier["correspondence"]["events"]] == ["root"]
    await read("inbox", inbox_id=back_id, cursor="independent", status=422)
    sent_detail = await read("sent", inbox_id=first["inbox_id"])
    assert [row["inbox_id"] for row in sent_detail["correspondence"]["events"]] == [back_id, "root"]
    received = await read("inbox", user="other-user", inbox_id=first["inbox_id"])
    assert [row["direction"] for row in received["correspondence"]["events"]] == ["sent", "sent"]
    assert not (await read("inbox", inbox_id="independent"))["correspondence"]["events"]
    # 旧调用按原件逐封返回，不吞掉原始记录。
    plain = await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid], params={"q": "other-user"})
    assert {row["inbox_id"] for row in plain.json()["events"]} == {"root", "independent", back_id}


async def test_sent_cursor_survives_a_new_reply_in_the_last_group(assistant_http):
    """翻页途中同组有新发信时，旧原件仍可定位分页边界，不丢掉下一组。"""
    client, factory, tokens = assistant_http
    run = await start_input_run(factory)
    async with factory.begin() as db:
        db.add(_letter("question"))
    current = await _consume_steer(factory, run, '@work:"inbox:question 确认安排" 请发通知，再回复原信。')
    older = await _invoke(current, "send_to_assistant", recipient_uid="other-user", title="通知", content="周五见。")
    reply = {"reply_to_inbox_id": "question", "title": "安排已确认", "content": "明天见。"}
    sent = await _invoke(current, "send_to_assistant", call_id="first", **reply)
    params = {"folder": "sent", "limit": 1}
    first = await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid], params=params)
    assert first.json()["next_cursor"] == sent["inbox_id"]
    await _invoke(current, "send_to_assistant", call_id="second", **reply)
    params["cursor"] = first.json()["next_cursor"]
    second = await client.get("/api/assistant/inbox", headers=tokens[SCOPE.uid], params=params)
    assert second.status_code == 200
    assert [row["inbox_id"] for row in second.json()["events"]] == [older["inbox_id"]]
