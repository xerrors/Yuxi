"""助理输入、工具投影、主动交付和停止竞态的集成测试辅助。"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from yuxi.modules.agents.input_messages import build_chat_input_message, serialize_input_message
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.services import cooperation
from yuxi.modules.agents.services.openai_events import OpenAIEventAdapter
from yuxi.modules.agents.services.public_items import publish_public_item
from yuxi.modules.agents.services.scheduler import claim_next_input
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.assistant.services.inbox import dispatch_inbox_event
from yuxi.modules.assistant.services.wakeups import SessionWakeupService, dispatch_wakeup
from yuxi.modules.channels.models import ChannelBinding
from yuxi.modules.extensions.tools.builtin.send import send
from yuxi.shared.datetime import utc_now


async def claim_inbox(db, inbox_id):
    """通过现有接收和队列入口启动收件对应的真实处理轮次。"""
    await dispatch_inbox_event(db, inbox_id)
    receiver = await db.scalar(select(Session).where(Session.thread_id == "input-thread").with_for_update())
    run_id = await claim_next_input(db=db, agent_session=receiver)
    return receiver, await db.get(AgentRun, run_id)


def paired_feishu(binding_id="paired", peer="peer", credential="test"):
    """构造已配对的本人私聊，绑定持久化由用例负责。"""
    return ChannelBinding(
        id=binding_id, uid=SCOPE.uid, provider="feishu", account="app", peer=peer, conversation="chat", credential=credential
    )


async def mark_running(db, run_id):
    """以统一的测试 Worker 领取 Run 并提交租约。"""
    run, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="owner", lease_seconds=60)
    assert acquired
    await db.commit()
    return run


async def schedule(db, run, call_id, *, channel=None):
    """为另一会话的真实输入登记条件回访。同一工具重试仍指向原输入。"""
    input_id = f"{run.id}:{call_id}"
    if await db.get(AgentInput, input_id) is None:
        target = await SessionRepository(db).add_session(uid=run.uid, agent_id="main", project_id="input-project")
        await AgentInputRepository(db).create(
            input_id=input_id,
            thread_id=target.thread_id,
            uid=run.uid,
            app_id=None,
            agent_slug=target.agent_id,
            kind="follow_up",
            messages=[serialize_input_message(build_chat_input_message("待核对任务"))],
        )
    return await SessionWakeupService(db, run_id=run.id, uid=run.uid, worker_id="owner").schedule(
        input_id=input_id, timeout_seconds=60, call_id=call_id, reason="回访", instruction="汇报结果", channel=channel
    )


async def start_wakeup(db, wake):
    """推进预约到期时间，派发后领取其唯一的执行段。"""
    row = await db.get(SessionWakeup, wake["wakeup_id"])
    row.due_at = utc_now() - timedelta(seconds=1)
    await db.commit()
    input_id = await dispatch_wakeup(db, row.id)
    assert input_id and await dispatch_wakeup(db, row.id) == input_id
    return await mark_running(db, (await db.get(AgentInput, input_id)).consumed_run_id)


async def prepare_reply(db, run, text, *, channel=None, call_id="say"):
    """用真实 send 工具、公开输出和终态事务代替远程模型调用。"""
    common = dict(session_record_id=run.session_record_id, turn_id=run.turn_id, run_id=run.id, content="", execution_status="completed")
    model = Message(
        **common,
        role="assistant",
        operation_id=f"model-{call_id}",
        message_type="model_audit",
        extra_metadata={},
    )
    db.add(model)
    await db.flush()
    await publish_public_item(
        db,
        run_id=run.id,
        worker_id="owner",
        operation_id=model.operation_id,
        role="assistant",
        key=f"call:{call_id}",
        item={"type": "function_call", "name": "send", "call_id": call_id, "status": "in_progress"},
    )
    tool = Message(
        **common,
        role="tool",
        operation_id=call_id,
        message_type="tool_audit",
        extra_metadata={"source_model_message_id": model.id, "tool_name": "send"},
    )
    db.add(tool)
    await db.flush()
    context = SimpleNamespace(uid=run.uid, thread_id=run.thread_id, run_id=run.id)
    result = await send.coroutine(runtime=SimpleNamespace(context=context), content=text, channel=channel)
    output = {
        "type": "function_call_output",
        "call_id": call_id,
        "output": json.dumps(result),
        "status": "completed",
    }
    return model.id, tool.id, output


async def publish_reply(db, run, text, *, channel=None, call_id="say"):
    """把已完成的工具结果投影为一条公开消息。"""
    model_id, message_id, output = await prepare_reply(db, run, text, channel=channel, call_id=call_id)
    await publish_public_item(db, run_id=run.id, worker_id="owner", operation_id=call_id, role="tool", key="output", item=output)
    return model_id, message_id


async def reply_and_complete(db, run, text, *, channel=None):
    """发布回复并提交当前执行和整轮终态。"""
    model_id, message_id = await publish_reply(db, run, text, channel=channel)
    await complete_reply(db, run, model_id)
    return message_id


async def complete_reply(db, run, model_id):
    """将给定模型消息登记为 Run 输出并完成 Turn。"""
    repo = AgentRunRepository(db)
    await repo.set_output_message(run.id, model_id, worker_id="owner")
    _, completed = await repo.set_terminal_status(run.id, status="completed", worker_id="owner")
    assert completed
    turn = await db.get(AgentTurn, run.turn_id)
    await AgentTurnRepository(db).set_terminal(turn, status="completed", result_run_id=run.id)
    await db.commit()


async def web_request(client, auth, *, key: str, **options):
    """从助理主会话的公开入口提交用户消息，保留实际凭据类型。"""
    event = {
        "type": "agent.session.input.message",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "请帮我核对并回报"}]}],
        "yuxi": {"mode": "follow_up", **options},
    }
    return await client.post(
        "/api/v1/agents/me/assistant/sessions/input-thread/events",
        headers={**auth, "Idempotency-Key": key},
        json={"events": [event]},
    )


async def pending_publication(factory):
    """停在工具执行结束、公开投影尚未写入的窗口。"""
    run = await start_input_run(factory)
    async with factory.begin() as db:
        db.add(paired_feishu())
        model_id, message_id, output = await prepare_reply(db, run, "原始正文", channel="feishu")
    adapter = OpenAIEventAdapter(run_id=run.id, turn_id=run.turn_id, thread_id=run.thread_id, worker_id="owner")
    return run, adapter, model_id, message_id, output


async def stop_before_member_cancellation(assistant_http, monkeypatch, run):
    """只推迟停止入口的逐成员处理，保留真实 HTTP、停止事务和后续 Worker 收敛。"""
    client, factory, tokens = assistant_http
    with monkeypatch.context() as patch:
        patch.setattr(cooperation, "reconcile_stopped_trees", AsyncMock())
        response = await client.post(
            f"/api/v1/agents/sessions/{run.thread_id}/events",
            headers={**tokens[SCOPE.uid], "Idempotency-Key": "stop-before-delivery"},
            json={"events": [{"type": "yuxi.session.tree.stop"}]},
        )
        assert response.status_code == 202
    async with factory() as db:
        assert await CooperationRepository(db).is_tree_stopped(run.runtime_scope_id)
        assert not (await db.get(Session, run.session_record_id)).queue_paused
        assert (await db.get(AgentRun, run.id)).status == "running"
