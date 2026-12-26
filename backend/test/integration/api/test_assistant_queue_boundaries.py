"""在真实领取事务中核对私聊、后台输入和网页追加的归属。"""

import pytest

from test.integration.services.agent_input_fixtures import SCOPE
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.repositories.messages import MessageRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services.inputs import accept_message_in_transaction
from yuxi.modules.agents.services.run_lifecycle import settle_run
from yuxi.modules.agents.services.runs import should_yield_for_steer
from yuxi.modules.agents.services.scheduler import claim_next_input

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
THREAD = "input-thread"


async def _queue(db, key, *, source="public_api", channel="web", origin=None, mode=None):
    """停在已接收、调度器尚未领取的窗口。"""
    accepted = await accept_message_in_transaction(
        db=db,
        scope=SCOPE,
        thread_id=THREAD,
        idempotency_key=key,
        mode=mode if channel == "web" else "follow_up",
        messages=[build_chat_input_message(key)],
        source=source,
        channel=channel,
        external_id=None if channel == "web" else key,
        origin_metadata=origin,
    )
    return accepted.receipt.input_id


async def _claim(db):
    """持锁领取并取得租约，后续追加从独立事务进入。"""
    receiver = await SessionRepository(db).lock_session_by_thread_id(THREAD)
    run_id = await claim_next_input(db=db, agent_session=receiver)
    run, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="owner", lease_seconds=60)
    assert acquired
    return run, receiver


async def _complete(db, run):
    """提交正式输出，核对结算没有被队列里的引导接管。"""
    output = await MessageRepository(db).add_message(run.session_record_id, "assistant", "完成", run_id=run.id, turn_id=run.turn_id)
    await AgentRunRepository(db).set_output_message(run.id, output.id, worker_id="owner")
    settled = await settle_run(db=db, run=run, worker_id="owner", status="completed", token_usage=None)
    assert settled.status == "completed"


@pytest.mark.parametrize(
    ("source", "channel", "origin"),
    [
        ("assistant_wakeup", "internal", {"wakeup_id": "trigger"}),
        ("assistant_channel", "feishu", {"inbox_id": "trigger"}),
    ],
)
async def test_separate_turn_retains_origin_before_and_after_claim(assistant_http, source, channel, origin):
    """独立任务不能混入网页批次或触发让位，执行中收到的追加也要另开一轮。"""
    client, factory, tokens = assistant_http
    async with factory.begin() as db:
        web = await _queue(db, "原来的网页追加", mode="steer")
        task = await _queue(db, "trigger", source=source, channel=channel, origin=origin)
    response = await client.post(
        f"/api/v1/agents/me/assistant/sessions/{THREAD}/events",
        headers={**tokens[SCOPE.uid], "Idempotency-Key": "promote-trigger"},
        json={"events": [{"type": "yuxi.session.input.promote", "input_id": task}]},
    )
    assert response.status_code == 409 and "单独执行" in response.text
    async with factory.begin() as db:
        # 即使任务已标为引导，仍只能合并它前后的两条网页输入。
        (await db.get(AgentInput, task)).kind = "steer"
        later = await _queue(db, "第二条网页追加", mode="steer")
        active, _ = await _claim(db)
        for item_id in (web, later):
            assert (await db.get(AgentInput, item_id)).consumed_run_id == active.id
    assert not await should_yield_for_steer(active.id)
    async with factory.begin() as db:
        await _complete(db, active)
        run, receiver = await _claim(db)
        assert (run.source, run.external_id, run.origin_metadata) == (source, "trigger", origin)
        receiver.config_snapshot = {**receiver.config_snapshot, "model": "test:new-model"}
    async with factory.begin() as db:
        queued = await _queue(db, "另一件事")
    assert not await should_yield_for_steer(run.id)
    async with factory.begin() as db:
        await _complete(db, run)
        pending = await db.get(AgentInput, queued)
        assert pending.kind == "steer" and pending.status == "pending"
        assert pending.input_payload["context_snapshot"]["model"] == "test:new-model"


async def test_ordinary_inbox_steer_preserves_the_active_snapshot(inbox_runtime):
    """普通外部收件仍允许本人越过后台任务接管，沿用本轮快照。"""
    async with inbox_runtime.begin() as db:
        await _queue(db, "通知", source="assistant_inbox", channel="inbox", origin={"inbox_id": "通知"})
        run, receiver = await _claim(db)
        receiver.config_snapshot = {**receiver.config_snapshot, "model": "test:new-model", "mcps": ["new-calendar"]}
    async with inbox_runtime.begin() as db:
        task = await _queue(db, "trigger", source="assistant_wakeup", channel="internal", origin={"wakeup_id": "trigger"})
        (await db.get(AgentInput, task)).kind = "steer"
        queued = await _queue(db, "请继续处理通知")
        request = await db.get(AgentInput, queued)
        assert request.input_payload["context_snapshot"] == run.input_payload["context_snapshot"]
    assert await should_yield_for_steer(run.id)


async def test_scheduled_assistant_input_uses_the_same_queue_rule_as_other_agents(assistant_http):
    """用户确认的日报和其他定时任务共用计划来源，不额外占用独立执行规则。"""
    _, factory, _ = assistant_http
    async with factory.begin() as db:
        receiver = await SessionRepository(db).lock_session_by_thread_id(THREAD)
        receiver.queue_paused = False
        await _queue(db, "trigger", source="scheduled_agent", channel="worker", origin={"scheduled_run_id": "trigger"})
        run, _ = await _claim(db)
    async with factory.begin() as db:
        await _queue(db, "接着处理")
    assert await should_yield_for_steer(run.id)
