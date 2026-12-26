"""助理在执行图启动前取消，以及整树停止与工具发布之间的交付边界。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.support.assistant_delivery import (
    pending_publication,
    stop_before_member_cancellation,
)
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.services import runner
from yuxi.modules.channels.models import ChannelDelivery, ChannelReply

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_stop_before_tool_publication_blocks_reply(assistant_http, monkeypatch):
    """工具成功后、公开前停止，不能再确认回复或登记飞书发件。"""
    _, factory, _ = assistant_http
    run, adapter, _, message_id, output = await pending_publication(factory)
    async with factory() as db:
        before = (await db.get(AgentTurn, run.turn_id)).next_output_index
    await stop_before_member_cancellation(assistant_http, monkeypatch, run)
    with pytest.raises(asyncio.CancelledError):
        await adapter._save("say", "tool", "output", output)
    # Worker 在发布事务回滚后才补做逐个 Run 的取消。
    assert await runner._confirmed_user_cancel(run.id)
    async with factory() as db:
        turn = await db.get(AgentTurn, run.turn_id)
        assert turn.status == "cancelling" and turn.next_output_index == before
        assert (await db.get(AgentRun, run.id)).status == "cancel_requested"
        assert not await db.scalar(select(ChannelDelivery))
        assert not await db.scalar(select(ChannelReply))
        assert not (await db.get(Message, message_id)).extra_metadata.get("public_items")


def _observe_worker(monkeypatch):
    """捕获发往 Redis 的公开事件，保留真实 worker 的持久取消轮询和输出事务。"""
    from yuxi.modules.agents.services import event_writer, run_lifecycle

    events = []

    async def collect(run_id, batch):
        events.extend(batch)

    async def no_signal(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(event_writer, "append_run_stream_events", collect)
    monkeypatch.setattr(runner, "wait_for_cancel_signal", no_signal)
    monkeypatch.setattr(run_lifecycle, "clear_cancel_signal", AsyncMock())
    monkeypatch.setattr(run_lifecycle, "purge_thread_checkpoint_history", AsyncMock())
    return events


async def _assert_cancelled_without_delivery(db, run_id, events):
    """从独立事务确认停止后无输出、待发或残留租约。"""
    run = await db.get(AgentRun, run_id)
    assert (run.status, run.error_type) == ("cancelled", "cancelled")
    assert run.worker_id is None and run.lease_expires_at is None and not run.runtime_cleanup_pending
    turn = await db.get(AgentTurn, run.turn_id)
    assert turn.status == "cancelled" and turn.result_run_id is None and run.output_message_id is None
    assert not await db.scalar(select(Message).where(Message.run_id == run.id, Message.role == "assistant"))
    assert not await db.scalar(select(ChannelDelivery)) and not await db.scalar(select(ChannelReply))
    assert [(event["type"], event["status"]) for event in events] == [("yuxi.session.run.settled", "cancelled")]


async def test_cancel_before_graph_stops_read_without_delivery(assistant_http, monkeypatch):
    """读取引用来信时取消，不等待读取完成，也不读取旧检查点或留下交付。"""
    from yuxi.modules.assistant.runtime import graph

    client, factory, tokens = assistant_http
    run = await start_input_run(factory, running=False)
    started, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def blocked_read(messages, *, context):
        started.set()
        try:
            await release.wait()
            return messages
        finally:
            stopped.set()

    events = _observe_worker(monkeypatch)
    monkeypatch.setattr(graph, "with_referenced_letters", blocked_read)
    read_checkpoint = AsyncMock()
    monkeypatch.setattr(runner, "get_agent_state_view", read_checkpoint)
    worker = asyncio.create_task(runner.process_agent_run({"job_try": 1}, run.id))
    try:
        await asyncio.wait_for(started.wait(), 5)
        target = {"turn_id": run.turn_id, "expected_run_id": run.id}
        response = await client.post(
            f"/api/v1/agents/me/assistant/sessions/{run.thread_id}/events",
            headers={**tokens[SCOPE.uid], "Idempotency-Key": "stop-before-graph"},
            json={"events": [{"type": "agent.session.input.cancel", "yuxi": target}]},
        )
        assert response.status_code == 202, response.text
        await asyncio.wait_for(asyncio.shield(worker), 5)
        assert stopped.is_set() and not release.is_set()
    finally:
        release.set()
        await asyncio.wait_for(worker, 5)
    read_checkpoint.assert_not_awaited()
    async with factory() as db:
        await _assert_cancelled_without_delivery(db, run.id, events)
