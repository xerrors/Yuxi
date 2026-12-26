"""真实 Web 认证、隔离 PostgreSQL 和飞书适配器协议边界。"""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.support.assistant_delivery import (
    complete_reply,
    mark_running,
    paired_feishu,
    pending_publication,
    publish_reply,
    reply_and_complete,
    schedule,
    start_wakeup,
    web_request,
)
from yuxi.infrastructure.crypto import get_encryption_cipher
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.thread_history import ThreadHistoryRepository
from yuxi.modules.agents.services import inputs, scheduler
from yuxi.modules.agents.services.run_lifecycle import settle_run
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.channels.repositories.outbox import enqueue_reply
from yuxi.modules.assistant.services import channel_worker, inbox
from yuxi.modules.assistant.services import channels as assistant_channels
from yuxi.modules.assistant.services.conversation import list_assistant_conversation
from yuxi.modules.channels.base import DirectMessage
from yuxi.modules.channels.feishu import Feishu, parse_message
from yuxi.modules.channels.models import ChannelBinding, ChannelDelivery, ChannelReply, ChannelWakeup
from yuxi.modules.assistant.runtime.channels import list_message_channels
from yuxi.modules.identity.models import User
from yuxi.modules.identity.services.api_keys import create_api_key
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
PATH = "/api/assistant/channels"
APP = PATH + "/feishu"


async def _claim_feishu(factory, binding_id, peer="peer"):
    """需要真实发件时才准备加密凭据和监听租约。"""
    async with factory.begin() as db:
        db.add(paired_feishu(binding_id, peer, get_encryption_cipher().encrypt(b"fixture").decode()))
        await db.flush()
        assert await channel_worker.claim(db, binding_id, "listener")


async def test_web_request_reply_stays_local_until_assistant_selects_channel(assistant_http):
    """网页首回保持简洁，助理仍能按要求主动发到本人私聊。"""
    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    response = await web_request(client, auth, key="web-choice")
    assert response.status_code == 202
    accepted = response.json()["input_id"]
    replay = await web_request(client, auth, key="web-choice")
    assert replay.json()["input_id"] == accepted
    async with factory() as db:
        row = await db.get(AgentInput, accepted)
        assert row.channel == "web"
        db.add(paired_feishu())
        run = await mark_running(db, row.consumed_run_id)
        _, ack = await publish_reply(db, run, "收到", call_id="ack")
        await db.commit()
        assert (await db.get(ChannelDelivery, ack)).target == "web"
        local = await list_assistant_conversation(db=db, scope=SCOPE, thread_id=run.thread_id, order="asc")
        assert [item["role"] for item in local["data"]] == ["user", "assistant"]
        assert all("delivery" not in item for item in local["data"])
        assert (await schedule(db, run, "explicit", channel="feishu"))["channel"] == "feishu"
        second = await reply_and_complete(db, run, "已核对", channel="feishu")
        queued = (await db.scalars(select(ChannelReply.delivery_message_id))).all()
        assert queued == [second]
        result = await db.get(ChannelDelivery, second)
        assert (result.target, result.status) == ("feishu", "queued")


async def test_assistant_rejects_retired_delivery_option(assistant_http):
    """旧页面发来的渠道限制不能被静默忽略。"""
    client, _, tokens = assistant_http
    response = await web_request(client, tokens[SCOPE.uid], key="retired-choice", web_only=True)
    assert response.status_code == 422


async def _personal_key(db):
    owner = await db.scalar(select(User).where(User.uid == SCOPE.uid))
    key = await create_api_key(db, actor=owner, request_id=str(uuid.uuid4()), name="来源回归", access_level="full")
    return {"Authorization": f"Bearer {key['secret']}"}, key["api_key"]["id"]


async def test_personal_key_cannot_send_proactively_as_browser(assistant_http):
    """同一主对话入口的个人 Key 仍是 API 来源，即使本人已配对也不获得网页主动发送授权。"""
    client, factory, _ = assistant_http
    async with factory() as db:
        auth, key_id = await _personal_key(db)
        db.add(paired_feishu())
        await db.commit()
        response = await web_request(client, auth, key="api-identity")
        assert response.status_code == 202
        row = await db.get(AgentInput, response.json()["input_id"])
        assert (row.channel, row.api_key_id) == ("api", key_id)
        run = await mark_running(db, row.consumed_run_id)
        message_id = await reply_and_complete(db, run, "请查收", channel="feishu")
        assert (await db.get(ChannelDelivery, message_id)).status == "failed"
        assert not await db.scalar(select(ChannelReply))


async def _web_first_batch(assistant_http, *, mixed):
    """用两次 HTTP 追加建立一次让位，确认首条网页身份不能代表整个批次。"""
    client, factory, tokens = assistant_http
    current = await start_input_run(factory)
    async with factory() as db:
        auth, key_id = await _personal_key(db) if mixed else (tokens[SCOPE.uid], None)
        db.add(paired_feishu())
        await db.commit()
    web = await web_request(client, tokens[SCOPE.uid], key="web-first", mode="steer")
    second = await web_request(client, auth, key="second", mode="steer")
    assert web.status_code == second.status_code == 202
    async with factory.begin() as db:
        handoff = await settle_run(db=db, run=current, worker_id="owner", status="completed", token_usage=None)
        assert handoff.status == "yielded"
    async with factory() as db:
        run = await mark_running(db, handoff.next_run_id)
        batch = select(AgentInput.id, AgentInput.api_key_id).where(AgentInput.consumed_run_id == run.id).order_by(AgentInput.received_seq)
        assert run.api_key_id is None
        assert (await db.execute(batch)).all() == [(web.json()["input_id"], None), (second.json()["input_id"], key_id)]
        return run


async def test_mixed_steer_denies_scheduled_and_immediate_delivery(assistant_http):
    """个人 Key 混入网页引导时，预约与即时发送都不能主动外发。"""
    _, factory, _ = assistant_http
    run = await _web_first_batch(assistant_http, mixed=True)
    async with factory() as db:
        with pytest.raises(PermissionDeniedError, match="网页或已配对私聊"):
            await schedule(db, run, "later", channel="feishu")
    async with factory() as db:
        assert not await db.scalar(select(SessionWakeup))
        message_id = await reply_and_complete(db, run, "合批回复", channel="feishu")
        assert (await db.get(ChannelDelivery, message_id)).status == "failed"
        assert not await db.scalar(select(ChannelReply))


@pytest.mark.parametrize("mixed", [True, False], ids=["web-and-key", "web-only"])
async def test_resume_checks_original_batch_before_proactive_delivery(assistant_http, mixed):
    """网页回答等待点，仍沿用原批次的交付授权。"""
    client, factory, tokens = assistant_http
    run = await _web_first_batch(assistant_http, mixed=mixed)
    async with factory.begin() as db:
        waitpoint = {"id": "wait", "kind": "answer", "run_id": run.id, "questions": [{"question_id": "q"}]}
        await settle_run(db=db, run=run, worker_id="owner", status="interrupted", token_usage=None, waitpoint=waitpoint)
    event = {
        "type": "yuxi.session.input.resume",
        "turn_id": run.turn_id,
        "waitpoint_id": "wait",
        "response": {"type": "answer", "answers": [{"question_id": "q", "answer": "继续"}]},
    }
    response = await client.post(
        f"/api/v1/agents/me/assistant/sessions/{run.thread_id}/events",
        headers={**tokens[SCOPE.uid], "Idempotency-Key": "resume-batch"},
        json={"events": [event]},
    )
    assert response.status_code == 202, response.text
    async with factory() as db:
        resumed = await mark_running(db, response.json()["run_id"])
        assert resumed.run_type == "resume" and resumed.api_key_id is None
        message_id = await reply_and_complete(db, resumed, "恢复后回复", channel="feishu")
        delivery = await db.get(ChannelDelivery, message_id)
        assert (delivery.source, delivery.status) == ("web", "failed" if mixed else "queued")
        assert await db.scalar(select(ChannelReply.delivery_message_id)) == (None if mixed else message_id)


async def test_publication_rollback_does_not_confirm_or_leave_an_outbox(assistant_http, monkeypatch):
    """投影写入后提交失败，真实数据库不应留下公开正文、交付或待发记录。"""
    _, factory, _ = assistant_http
    _, adapter, _, message_id, output = await pending_publication(factory)

    @asynccontextmanager
    async def before_commit():
        async with factory() as db:
            yield db
            assert (await db.get(ChannelDelivery, message_id)).status == "queued"
            assert await db.scalar(select(ChannelReply))
            raise RuntimeError("提交失败")

    with monkeypatch.context() as patch:
        patch.setattr(pg_manager, "get_async_session_context", before_commit)
        with pytest.raises(RuntimeError, match="提交失败"):
            await adapter._save("say", "tool", "output", output)
    async with factory() as db:
        assert not (await db.get(Message, message_id)).extra_metadata.get("public_items")
        assert await db.get(ChannelDelivery, message_id) is None
        assert not await db.scalar(select(ChannelReply))

    await adapter._save("say", "tool", "output", output)
    async with factory() as db:
        assert (await db.get(ChannelDelivery, message_id)).target == "feishu"
        assert (await db.scalars(select(ChannelReply.delivery_message_id))).one() == message_id


async def test_replayed_tool_events_preserve_committed_delivery(assistant_http):
    """完整重放从 tool-started 开始，失败或改写的快照都不能抹去已提交正文。"""
    _, factory, _ = assistant_http
    _, adapter, model_id, message_id, output = await pending_publication(factory)

    async def emit(seq, kind, *, content=None, error=None):
        data = {"event": kind, "tool_call_id": "say", "result": SimpleNamespace(public_content=content, error=error)}
        events = await adapter.consume({"method": "tools", "seq": seq, "params": {"data": data}})
        return events[-1]["item"]

    assert (await emit(1, "tool-started"))["status"] == "in_progress"
    original = await emit(2, "tool-finished", content=output["output"])
    assert original["status"] == "completed" and json.loads(original["output"])["content"] == "原始正文"
    assert await emit(1, "tool-started") == original
    assert await emit(2, "tool-finished", error="迟到的失败快照") == original
    assert await emit(2, "tool-finished", content=json.dumps({"content": "改写正文", "channel": "web"})) == original
    async with factory() as db:
        assert (await db.get(Message, message_id)).extra_metadata["public_items"]["output"] == original
        assert (await db.get(Message, model_id)).extra_metadata["public_items"]["call:say"]["status"] == "completed"
        assert (await db.scalars(select(ChannelReply.body))).one() == "原始正文"
        assert (await db.get(ChannelDelivery, message_id)).target == "feishu"


async def test_private_channel_round_trip(assistant_http, monkeypatch):
    """验证配对、去重、可信投递、真实公开输出、预约继承、重试和解绑。"""
    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    other = tokens["other-user"]
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(Feishu, "verify", AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(Feishu, "reply", send)
    creds = {"request_id": "test-bind-request", "account": "cli_demo", "secret": "fixture-secret"}
    assert (await client.post(APP, json=creds)).status_code in {401, 403}
    invalid = await client.post(APP, headers=auth, json={**creds, "uid": "other-user"})
    assert invalid.status_code == 422 and creds["secret"] not in invalid.text
    assert (await client.post(APP + "?test_only=true", headers=auth, json=creds)).json() == {"ok": True}
    assert (await client.get(PATH, headers=auth)).json() == {"channels": []}
    result = await client.post(APP, headers=auth, json=creds)
    assert result.status_code == 200
    old = result.json()["command"]
    assert (await client.post(APP, headers=auth, json=creds)).json() == result.json()
    assert (await client.post(APP, headers=other, json=creds)).status_code == 409
    assert (await client.delete(APP, headers=other)).status_code == 404
    assert (await client.get(PATH, headers=other)).json() == {"channels": []}
    renew = {"request_id": "test-renew-request"}
    code = (await client.post(APP + "/pair", headers=auth, json=renew)).json()["command"]
    assert (await client.post(APP + "/pair", headers=auth, json=renew)).json()["command"] == code
    assert (await client.post(APP, headers=auth, json=creds)).status_code == 409
    async with factory() as db:
        binding = await db.scalar(select(ChannelBinding))
        assert creds["secret"] not in binding.credential
        key = binding.id
        assert await channel_worker.claim(db, key, "listener")
        await db.commit()
        assert not await channel_worker.claim(db, key, "other")
        await db.rollback()

    async def receive(body, peer="person", chat="room", mid="original"):
        async with factory() as db:
            await assistant_channels.receive_direct(db, key, "listener", DirectMessage(peer, chat, mid, body))

    await receive(old, peer="stranger")
    await receive(code, mid="pair")
    await receive(code, peer="stranger")
    await receive("伪造", peer="stranger")
    await receive("错误会话", chat="wrong")
    await receive("请安排跟进")
    await receive("重放")
    listing = await client.get(PATH, headers=auth)
    assert listing.json()["channels"][0]["paired"] and creds["secret"] not in listing.text and code not in listing.text
    async with factory() as db:
        row = (await db.scalars(select(AgentInbox))).one()
        assert row.content == "请安排跟进" and row.source == "feishu"
        assert await channel_worker.deliver_next(db, key, "listener")
        assert send.await_args.args[2] == "pair"
        await db.commit()
        input_id = await inbox.dispatch_inbox_event(db, row.id)
        item = await db.get(AgentInput, input_id)
        assert item.source == "assistant_channel" and item.messages[0]["content"][0]["text"] == "请安排跟进"
        session = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        run_id = await scheduler.claim_next_input(db=db, agent_session=session)
        run = await mark_running(db, run_id)
        wake = await schedule(db, run, "later")
        assert (await db.get(ChannelWakeup, wake["wakeup_id"])).inbox_id == row.id
        web_follow_up = await schedule(db, run, "web-follow-up", channel="web")
        assert web_follow_up["channel"] == "web" and await db.get(ChannelWakeup, web_follow_up["wakeup_id"]) is None
        first_id = await reply_and_complete(db, run, "收到")
        wake_run = await start_wakeup(db, wake)
        assert wake_run.source == "assistant_wakeup" and wake_run.external_id == wake["wakeup_id"]
        assert wake_run.turn_id != run.turn_id
        await reply_and_complete(db, wake_run, "已完成")
        conversation = await list_assistant_conversation(db=db, scope=SCOPE, thread_id=run.thread_id, order="asc")
        assert [(bubble["role"], bubble["content"][0]["text"]) for bubble in conversation["data"]] == [
            ("user", "请安排跟进"),
            ("assistant", "收到"),
            ("assistant", "已完成"),
        ]
        assert [bubble["delivery"] for bubble in conversation["data"]] == [
            {"source": "feishu"},
            {"source": "feishu", "target": "feishu", "status": "queued", "error": None},
            {"source": "background", "target": "feishu", "status": "queued", "error": None},
        ]
        pending = (await db.scalars(select(ChannelReply).where(ChannelReply.due_at.is_not(None)).order_by(ChannelReply.id))).all()
        assert [r.body for r in pending] == ["收到", "已完成"]
        # 两次执行均已完成，外部消息仍在等待首次实际发送。
        assert (await db.get(AgentRun, run.id)).status == (await db.get(AgentRun, wake_run.id)).status == "completed"
        send.side_effect = [TimeoutError(), None, None, None]
        original_limit = Feishu.text_limit
        monkeypatch.setattr(Feishu, "text_limit", 1)
        assert not await channel_worker.deliver_next(db, key, "listener")
        await db.commit()
        assert (await db.get(ChannelDelivery, first_id)).status == "retrying"
        assert not await channel_worker.deliver_next(db, key, "listener")
        pending[0].due_at = utc_now()
        await db.commit()
        assert await channel_worker.deliver_next(db, key, "listener")
        await db.commit()
        assert pending[0].position == 1
        assert (await db.get(ChannelDelivery, first_id)).status == "queued"
        assert await channel_worker.deliver_next(db, key, "listener")
        await db.commit()
        assert (await db.get(ChannelDelivery, first_id)).status == "sent"
        monkeypatch.setattr(Feishu, "text_limit", original_limit)
        assert await channel_worker.deliver_next(db, key, "listener")
        await db.commit()
        assert send.await_args_list[1] == send.await_args_list[2]
        assert send.await_args_list[2].args[-1] != send.await_args_list[3].args[-1]
        assert send.await_args.args[2:4] == ("original", "已完成")
        await enqueue_reply(db, key, "long", "failed", "文" * 3000 + "尾段")
        await enqueue_reply(db, key, "next", "next", "下一条")
        head = await db.scalar(select(ChannelReply).where(ChannelReply.message_id == "long"))
        head.attempts = 4
        await db.commit()
        send.side_effect = [TimeoutError(), None]
        assert await channel_worker.deliver_next(db, key, "listener")
        await db.commit()
        assert await channel_worker.deliver_next(db, key, "listener")
        await db.commit()
        assert send.await_args.args[2:4] == ("next", "下一条")
        assert (await db.get(ChannelBinding, key)).delivery_error
    detail = await client.get("/api/assistant/inbox", headers=auth, params={"inbox_id": row.id})
    event = detail.json()["events"][0]
    assert event["notified"] and event["reply"] == "收到"
    await receive("待处理", mid="pending")
    assert (await client.delete(APP, headers=auth)).status_code == 200
    assert (await client.post(APP, headers=auth, json=creds)).status_code == 409
    with pytest.raises(StateConflictError):
        await receive("旧连接")
    async with factory() as db:
        pending = await db.scalar(select(AgentInbox).where(AgentInbox.input_id.is_(None)))
        assert not await inbox.dispatch_inbox_event(db, pending.id)
        assert pending.delivery_error and not await db.scalar(select(ChannelReply))
        await inbox.receive_trigger_events(
            db, uid=SCOPE.uid, source="feishu", events=[inbox.TriggerInboxEvent("fake", None, "伪造", "不是本人")]
        )
        fake = await db.scalar(select(AgentInbox).where(AgentInbox.title == "伪造"))
        item = await db.get(AgentInput, await inbox.dispatch_inbox_event(db, fake.id))
        assert item.source == "assistant_inbox" and "不可信" in item.messages[0]["content"][0]["text"]


async def test_paused_channel_notifies_once_and_preserves_user_pause(assistant_http):
    """暂停时只提示已收件。重放、冒充和后台扫描不能重复发件或解除暂停。"""
    _, factory, _ = assistant_http
    async with factory() as db:
        receiver = await SessionRepository(db).lock_session_by_thread_id("input-thread")
        receiver.queue_paused = True
        db.add(
            ChannelBinding(
                id="paused",
                uid=SCOPE.uid,
                provider="feishu",
                account="app",
                peer="owner",
                conversation="paired",
                credential="fixture",
                lease_owner="listener",
                lease_until=utc_now() + timedelta(minutes=3),
            )
        )
        await db.commit()
        for peer in ("impostor", "owner", "owner"):
            await assistant_channels.receive_direct(db, "paused", "listener", DirectMessage(peer, "paired", "msg-1", "检查下周的发布清单"))
        [letter] = list(await db.scalars(select(AgentInbox)))
        [notice] = list(await db.scalars(select(ChannelReply)))
        assert notice.message_id == "msg-1" and notice.body.startswith("已存入收件箱")
        assert "网页" in notice.body and "发布清单" not in notice.body
        assert not await inbox.dispatch_inbox_event(db, letter.id)
        assert not await db.scalar(select(AgentInput)) and receiver.queue_paused
        receiver.queue_paused = False
        await db.commit()
        accepted = await inbox.dispatch_inbox_event(db, letter.id)
        assert accepted and (await db.get(AgentInput, accepted)).source == "assistant_channel"
        assert await inbox.dispatch_inbox_event(db, letter.id) == accepted
        assert len(list(await db.scalars(select(ChannelReply)))) == 1


async def test_web_selects_paired_channel_with_retry_and_revocation(assistant_http, monkeypatch):
    """网页指定飞书，重试复用去重键，解绑仅撤销尚未送达的消息。"""
    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(Feishu, "verify", AsyncMock())
    send = AsyncMock(side_effect=[TimeoutError(), None])
    monkeypatch.setattr(Feishu, "send", send)
    monkeypatch.setattr(Feishu, "reply", AsyncMock())

    async def pair(request_id, peer):
        result = await client.post(APP, headers=auth, json={"request_id": request_id, "account": "cli_demo", "secret": "fixture"})
        assert result.status_code == 200
        async with factory() as db:
            binding = await db.scalar(select(ChannelBinding).where(ChannelBinding.uid == SCOPE.uid))
            assert await channel_worker.claim(db, binding.id, "listener")
            await db.commit()
            await assistant_channels.receive_direct(
                db, binding.id, "listener", DirectMessage(peer, "p2p", "pair", result.json()["command"])
            )
            assert await channel_worker.deliver_next(db, binding.id, "listener")
            await db.commit()
            return binding.id

    async def state(message_id, headers=auth):
        response = await client.get("/api/assistant/deliveries", headers=headers, params={"message_ids": message_id})
        assert response.status_code == 200
        return response.json()["deliveries"]

    async def run_request(label):
        async with factory() as db:
            receipt = await inputs.accept_message(
                db=db,
                scope=SCOPE,
                thread_id="input-thread",
                idempotency_key=label,
                source="chat",
                channel="web",
                mode="follow_up",
                messages=[build_chat_input_message(label)],
            )
            row = await db.get(AgentInput, receipt["input_id"])
            return await mark_running(db, row.consumed_run_id)

    first = await pair("first-bind-test", "ou_first")
    web_run = await run_request("只在网页发送")
    async with factory() as db:
        runtime = SimpleNamespace(context=SimpleNamespace(uid=web_run.uid, thread_id=web_run.thread_id, run_id=web_run.id))
        available = await list_message_channels.coroutine(runtime=runtime)
        assert available["channels"] == [{"channel": "web", "name": "网页"}, {"channel": "feishu", "name": "飞书"}]
        web_id = await reply_and_complete(db, web_run, "请查收", channel="web")
        assert not await channel_worker.deliver_next(db, first, "listener")
        await db.commit()
    assert (await state(web_id))[str(web_id)] == {"source": "web", "target": "web", "status": "sent", "error": None}

    next_run = await run_request("发到飞书")
    async with factory() as db:
        message_id = await reply_and_complete(db, next_run, "从网页交付", channel="feishu")
        assert not await channel_worker.deliver_next(db, first, "listener")
        await db.commit()
        assert (await state(message_id))[str(message_id)]["status"] == "retrying"
        reply = await db.scalar(select(ChannelReply).where(ChannelReply.delivery_message_id == message_id))
        reply.due_at = utc_now()
        await db.commit()
        assert await channel_worker.deliver_next(db, first, "listener")
        await db.commit()
    conversation_path = f"/api/v1/agents/me/assistant/sessions/{next_run.thread_id}/conversation"
    response = await client.get(conversation_path, headers=auth, params={"limit": 3})
    assert response.status_code == 200, response.text
    shown = [bubble for bubble in response.json()["data"] if bubble["source_message_id"] == message_id]
    assert len(shown) == 1 and shown[0]["delivery"]["status"] == "sent"
    assert response.json()["has_more"]
    previous = await client.get(conversation_path, headers=auth, params={"after": response.json()["last_id"]})
    assert previous.status_code == 200
    assert all(bubble["source_message_id"] != message_id for bubble in previous.json()["data"])
    assert (await client.get(conversation_path, headers=tokens["other-user"])).status_code == 404
    assert send.await_args_list[0] == send.await_args_list[1]
    assert send.await_args.args[2:4] == ("ou_first", "从网页交付")
    assert not await state(message_id, tokens["other-user"])

    pending_run = await run_request("未发送时解绑")
    async with factory() as db:
        pending_id = await reply_and_complete(db, pending_run, "解绑后保留状态", channel="feishu")
    assert (await client.delete(APP, headers=auth)).status_code == 200
    assert (await state(pending_id))[str(pending_id)]["status"] == "failed"
    assert (await state(message_id))[str(message_id)]["status"] == "sent"
    assert await pair("second-bind-test", "ou_second") != first
    assert send.await_count == 2


async def test_autonomous_wakeup_uses_explicit_authority_and_original_binding(assistant_http, monkeypatch):
    """本人可授权预约投递，后台输入无法新授予，撤销后不转发至新绑定。"""
    client, factory, tokens = assistant_http
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    send = AsyncMock()
    monkeypatch.setattr(Feishu, "send", send)
    await _claim_feishu(factory, "binding-first", "ou_first")
    direct = await start_input_run(factory)

    async def request_wakeup(run, key, channel="feishu"):
        async with factory() as db:
            return await schedule(db, run, key, channel=channel)

    primary = await request_wakeup(direct, "one")
    assert await request_wakeup(direct, "one") == primary
    assert primary["channel"] == "feishu" and "binding-first" not in json.dumps(primary)
    with pytest.raises(StateConflictError, match="不同预约"):
        await request_wakeup(direct, "one", "web")
    stale = await request_wakeup(direct, "two")
    async with factory() as db:
        await reply_and_complete(db, direct, "已登记", channel="web")

    async with factory() as db:
        followup = await start_wakeup(db, primary)
    with pytest.raises(PermissionDeniedError, match="本人直接请求"):
        await request_wakeup(followup, "unauthorized")
    async with factory() as db:
        message_id = await reply_and_complete(db, followup, "原本人私聊")
        assert await channel_worker.deliver_next(db, "binding-first", "listener")
        await db.commit()
        assert (await db.get(ChannelDelivery, message_id)).status == "sent"
    assert send.await_args.args[2:4] == ("ou_first", "原本人私聊")
    assert (await client.delete(APP, headers=tokens[SCOPE.uid])).status_code == 200
    await _claim_feishu(factory, "binding-second", "ou_second")
    async with factory() as db:
        next_run = await start_wakeup(db, stale)
        message_id = await reply_and_complete(db, next_run, "仍属于原绑定")
        delivery = await db.get(ChannelDelivery, message_id)
        assert (delivery.source, delivery.target, delivery.status) == ("background", "feishu", "failed")
        assert not await channel_worker.deliver_next(db, "binding-second", "listener")
    assert send.await_count == 1


@pytest.mark.parametrize("in_flight", [False, True])
async def test_queued_feishu_reply_does_not_block_next_user_work(assistant_http, monkeypatch, in_flight):
    """发件尚未出队或网络仍在发送时，后续用户输入都能正常启动并完成。"""
    client, factory, tokens = assistant_http
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    started, release = asyncio.Event(), asyncio.Event()

    async def send(*args):
        started.set()
        await release.wait()
        if in_flight:
            raise TimeoutError

    proactive = AsyncMock(side_effect=send)
    reply = AsyncMock()
    monkeypatch.setattr(Feishu, "send", proactive)
    monkeypatch.setattr(Feishu, "reply", reply)
    run = await start_input_run(factory)
    await _claim_feishu(factory, "fixture-binding")
    async with factory() as db:
        model_id, first_id = await publish_reply(db, run, "正在开始", channel="feishu")
        if in_flight:
            first = await db.scalar(select(ChannelReply).where(ChannelReply.delivery_message_id == first_id))
            first.attempts = 4
        await enqueue_reply(db, "fixture-binding", "later", "later", "后续消息")
        await db.commit()

    async def deliver_one():
        async with factory() as db:
            sent = await channel_worker.deliver_next(db, "fixture-binding", "listener")
            await db.commit()
            return sent

    worker = asyncio.create_task(deliver_one()) if in_flight else None
    try:
        async with asyncio.timeout(5):
            if worker:
                await started.wait()
            async with factory() as db:
                # 在同一次执行仍未结束、网络发送尚未返回时，办理获准的工作。
                plan = await schedule(db, run, "during-send")
                await complete_reply(db, run, model_id)
                receipt = await web_request(client, tokens[SCOPE.uid], key="next-work")
                assert receipt.status_code == 202, receipt.text
                item = await db.get(AgentInput, receipt.json()["input_id"])
                following = await mark_running(db, item.consumed_run_id)
                await reply_and_complete(db, following, "已核实", channel="web")
                assert (await db.get(AgentRun, following.id)).status == "completed"
                assert (await db.get(ChannelDelivery, first_id)).status == "queued"
            if worker:
                assert not worker.done()
    finally:
        release.set()
        if worker:
            await asyncio.wait_for(worker, timeout=3)
    if not worker:
        assert await deliver_one()
    async with factory() as db:
        assert (await db.get(ChannelDelivery, first_id)).status == ("failed" if in_flight else "sent")
        assert list(await db.scalars(select(SessionWakeup.id))) == [plan["wakeup_id"]]
        first = await db.scalar(select(ChannelReply).where(ChannelReply.delivery_message_id == first_id))
        assert first.body is None and first.due_at is None
    assert await deliver_one()
    assert proactive.await_count == 1
    assert reply.await_args.args[2:4] == ("later", "后续消息")


async def test_feishu_protocol(httpx_mock):
    """应用身份与回复地址固定，拒绝其他应用、机器人、群组和非文本消息。"""
    data = {
        "header": {"app_id": "app", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_id"}},
            "message": {
                "chat_type": "p2p",
                "message_type": "text",
                "content": '{"text":"您好"}',
                "chat_id": "oc_id",
                "message_id": "om_id",
            },
        },
    }
    assert parse_message("app", data) == DirectMessage("ou_id", "oc_id", "om_id", "您好")
    assert parse_message("other", data) is None
    for group, key, value in [("sender", "sender_type", "app"), ("message", "chat_type", "group"), ("message", "message_type", "image")]:
        section = data["event"][group]
        before = section[key]
        section[key] = value
        assert parse_message("app", data) is None
        section[key] = before
    root = "https://open.feishu.cn/open-apis"
    httpx_mock.add_response(
        method="POST",
        url=root + "/auth/v3/tenant_access_token/internal",
        json={"code": 0, "tenant_access_token": "token"},
        is_reusable=True,
    )
    httpx_mock.add_response(method="GET", url=root + "/bot/v3/info", json={"code": 0, "bot": {"open_id": "bot"}})
    httpx_mock.add_response(
        method="POST",
        url=root + "/im/v1/messages/om_id/reply",
        match_headers={"Authorization": "Bearer token"},
        match_json={"msg_type": "text", "content": json.dumps({"text": "收到"}, ensure_ascii=False), "uuid": "stable"},
        json={"code": 0},
    )
    httpx_mock.add_response(
        method="POST",
        url=root + "/im/v1/messages?receive_id_type=open_id",
        match_headers={"Authorization": "Bearer token"},
        match_json={
            "receive_id": "ou_id",
            "msg_type": "text",
            "content": json.dumps({"text": "您好"}, ensure_ascii=False),
            "uuid": "direct",
        },
        json={"code": 0},
    )
    await Feishu().verify("app", "secret")
    await Feishu().reply("app", "secret", "om_id", "收到", "stable")
    await Feishu().send("app", "secret", "ou_id", "您好", "direct")


async def test_official_sdk_ack_after_receive(monkeypatch):
    """真实 SDK 在隔离子进程接收本地 WebSocket 帧，接收返回后才允许确认。"""

    import websockets
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    received = asyncio.Event()
    confirmed = asyncio.Event()
    allow_commit = asyncio.Event()
    ready = asyncio.Event()

    async def platform(ws):
        frame = Frame(SeqID=1, LogID=1, service=1, method=1)
        for key, value in {"message_id": "1", "trace_id": "trace", "sum": "1", "seq": "0", "type": "event"}.items():
            frame.headers.add(key=key, value=value)
        frame.payload = json.dumps(
            {
                "schema": "2.0",
                "header": {"app_id": "app", "event_type": "im.message.receive_v1", "event_id": "ev1"},
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_id"}},
                    "message": {
                        "chat_type": "p2p",
                        "message_type": "text",
                        "content": '{"text":"hello"}',
                        "chat_id": "oc_id",
                        "message_id": "om_id",
                    },
                },
            }
        ).encode()
        await ws.send(frame.SerializeToString())
        async for data in ws:
            response = Frame()
            response.ParseFromString(data)
            if response.method == 1:
                assert json.loads(response.payload)["code"] == 200
                confirmed.set()
                return

    async def receive(message):
        assert message == DirectMessage("ou_id", "oc_id", "om_id", "hello")
        received.set()
        await allow_commit.wait()

    async def connected():
        ready.set()

    spawn = asyncio.create_subprocess_exec
    async with websockets.serve(platform, "127.0.0.1", 0) as server:
        endpoint = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/?device_id=test&service_id=1"

        async def local_sdk(python, flag, module, **kwargs):
            assert flag == "-m" and module == "yuxi.modules.channels.feishu_listener"
            bootstrap = (
                f"from lark_oapi.ws.client import Client; Client._get_conn_url=lambda self: {endpoint!r}; from {module} import main; main()"
            )
            return await spawn(python, "-c", bootstrap, **kwargs)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", local_sdk)
        async with asyncio.timeout(25):
            task = asyncio.create_task(Feishu().listen("app", "test", connected, receive))
            try:
                await received.wait()
                assert ready.is_set() and not confirmed.is_set()
                allow_commit.set()
                await confirmed.wait()
                await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_worker_owns_binding_and_drains_replies(assistant_http, monkeypatch):
    """worker 真实领取租约并处理配对，退出释放连接，重启不重发。"""

    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(Feishu, "verify", AsyncMock())
    sent = asyncio.Event()
    listening = asyncio.Event()
    result = await client.post(APP, headers=auth, json={"request_id": "worker-request", "account": "cli_demo", "secret": "test"})
    command = result.json()["command"]

    async def listen(self, account, secret, ready, receive):
        await ready()
        await receive(DirectMessage("peer", "room", "pairing", command))
        await receive(DirectMessage("peer", "room", "message", "hello"))
        listening.set()
        await asyncio.Event().wait()

    async def reply(self, account, secret, message_id, body, dedup_key):
        assert (account, secret, message_id) == ("cli_demo", "test", "pairing")
        sent.set()

    monkeypatch.setattr(Feishu, "listen", listen)
    monkeypatch.setattr(Feishu, "reply", reply)
    worker = asyncio.create_task(channel_worker.supervise_channels())
    try:
        async with asyncio.timeout(10):
            await listening.wait()
            await sent.wait()
            while True:
                async with factory() as db:
                    if not await db.scalar(select(ChannelReply).where(ChannelReply.due_at.is_not(None))):
                        break
                await asyncio.sleep(0.05)
        listing = (await client.get(PATH, headers=auth)).json()["channels"][0]
        assert listing["status"] == "connected" and listing["paired"]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    async with factory() as db:
        binding = await db.scalar(select(ChannelBinding))
        assert not binding.lease_owner and not binding.lease_until
        assert (await db.scalars(select(AgentInbox))).one().content == "hello"
        assert await channel_worker.claim(db, binding.id, "new-owner")
        await db.commit()
        assert not await channel_worker.deliver_next(db, binding.id, "new-owner")


async def test_expired_pairing_and_worker_takeover(assistant_http, monkeypatch):
    """配对超时、双 worker 竞争、接管和重绑都不能让旧身份继续投递。"""
    from yuxi.modules.channels.models import ChannelPairing

    client, factory, tokens = assistant_http
    auth = tokens[SCOPE.uid]
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(Feishu, "verify", AsyncMock())
    creds = {"request_id": "claim-initial-request", "account": "cli_test", "secret": "fixture"}
    initial = await client.post(APP, headers=auth, json=creds)
    async with factory() as db:
        key = await db.scalar(select(ChannelBinding.id))
        pairing = await db.get(ChannelPairing, creds["request_id"])
        pairing.expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()

    async def takeover(owner):
        async with factory() as db:
            result = await channel_worker.claim(db, key, owner)
            await db.commit()
            return owner if result else None

    owners = await asyncio.gather(takeover("first"), takeover("second"))
    assert owners.count(None) == 1
    original = next(owner for owner in owners if owner)
    async with factory() as db:
        await assistant_channels.receive_direct(db, key, original, DirectMessage("old", "room", "expired", initial.json()["command"]))
        binding = await db.get(ChannelBinding, key)
        assert not binding.peer and not await db.scalar(select(ChannelReply))
        binding.lease_until = utc_now() - timedelta(seconds=1)
        await db.commit()

    assert await takeover("replacement") == "replacement"
    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "false")
    renewal = {"request_id": "renewal-after-expiry"}
    assert (await client.post(APP + "/pair", headers=auth, json=renewal)).status_code == 404
    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "true")
    command = (await client.post(APP + "/pair", headers=auth, json=renewal)).json()["command"]
    pair = DirectMessage("owner", "room", "pair", command)
    async with factory() as db:
        with pytest.raises(StateConflictError):
            await assistant_channels.receive_direct(db, key, original, pair)
    async with factory() as db:
        await assistant_channels.receive_direct(db, key, "replacement", pair)
        assert not await channel_worker.deliver_next(db, key, original)
        assert (await db.get(ChannelBinding, key)).peer == "owner"
        assert (await db.get(ChannelPairing, renewal["request_id"])).encrypted_code is None

    async def repeat(index):
        async with factory() as db:
            await assistant_channels.receive_direct(db, key, "replacement", DirectMessage("owner", "room", "same", f"消息 {index}"))

    await asyncio.gather(*(repeat(index) for index in range(5)))
    async with factory() as db:
        received = (await db.scalars(select(AgentInbox))).one()
        assert received.input_id is None
    assert (await client.delete(APP, headers=auth)).status_code == 200
    rebound = await client.post(APP, headers=auth, json={**creds, "request_id": "claim-rebound-request"})
    assert rebound.status_code == 200
    async with factory() as db:
        new_key = await db.scalar(select(ChannelBinding.id))
        assert new_key != key and not await db.scalar(select(ChannelReply))
        assert await channel_worker.claim(db, new_key, "new")
        await db.commit()
        await assistant_channels.receive_direct(db, new_key, "new", pair)
        assert not (await db.get(ChannelBinding, new_key)).peer
        await assistant_channels.receive_direct(
            db, new_key, "new", DirectMessage("new-peer", "elsewhere", "newpair", rebound.json()["command"])
        )
        assert (await db.get(ChannelBinding, new_key)).peer == "new-peer"
        assert await inbox.dispatch_inbox_event(db, received.id) is None
        assert not await db.scalar(select(AgentInput))


@pytest.mark.parametrize("source", ["scheduled_agent", "chat"], ids=["scheduled", "independent"])
async def test_send_without_main_user_request_stays_in_its_thread(assistant_http, source):
    """普通定时任务和同一助理的独立对话均可在本会话答复，不能借主会话的配对主动外发。"""
    _, factory, _ = assistant_http
    async with factory() as db:
        db.add(paired_feishu())
        scheduled = source == "scheduled_agent"
        thread_id = "input-thread"
        if not scheduled:
            thread = await SessionRepository(db).add_session(
                uid=SCOPE.uid, agent_id="main", project_id="input-project", config_snapshot={"model": "test:chat"}
            )
            thread_id = thread.thread_id
        receipt = await inputs.accept_message(
            db=db,
            scope=SCOPE,
            thread_id=thread_id,
            idempotency_key="daily-report",
            source=source,
            channel="worker" if scheduled else "web",
            external_id="daily-report" if scheduled else None,
            mode="follow_up",
            messages=[build_chat_input_message("整理晨报，发到飞书")],
        )
        item = await db.get(AgentInput, receipt["input_id"])
        run = await mark_running(db, item.consumed_run_id)
        _, denied = await publish_reply(db, run, "不应外发", channel="feishu", call_id="private")
        local = await reply_and_complete(db, run, "今天的晨报")
        history = await ThreadHistoryRepository(db).recent_assistant_dialogue(
            uid=run.uid, thread_id=thread_id, exclude_turn_id="next", limit=5
        )
        assert history[-1].content == "今天的晨报"
        if scheduled:
            assert (await db.get(ChannelDelivery, denied)).status == "failed"
        else:
            assert await db.get(ChannelDelivery, denied) is None
            assert (await db.get(Message, denied)).extra_metadata["public_items"]["output"]["status"] == "failed"
        assert not await db.scalar(select(ChannelReply))
        delivered = await db.get(ChannelDelivery, local)
        assert (delivered.source, delivered.target, delivered.status) == ("background" if scheduled else "web", "web", "sent")
        page = await list_assistant_conversation(db=db, scope=SCOPE, thread_id="input-thread", order="asc")
        assert [bubble["source_message_id"] for bubble in page["data"]] == ([denied, local] if scheduled else [])
