"""真实 PostgreSQL 验证后续意图、竞争、来源和取消。"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select

from test.integration.services.agent_input_fixtures import SCOPE, send_input, sessions, start_input_run  # noqa: F401
from test.integration.support.assistant_inbox import inbox_runtime as inbox_runtime
from yuxi.modules.agents.input_messages import build_chat_input_message, serialize_input_message
from yuxi.modules.agents.models.cooperation import CooperationRuntime
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services import cooperation, run_lifecycle, threads
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.assistant.repositories.wakeups import SessionWakeupRepository
from yuxi.modules.assistant.services import github as assistant_github
from yuxi.modules.assistant.services import wakeups as service
from yuxi.modules.assistant.services.delegation_reports import DelegationOptions
from yuxi.modules.channels.models import ChannelBinding, ChannelRoute, ChannelWakeup
from yuxi.modules.extensions.triggers import github_watch
from yuxi.modules.identity.models import User
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, PermissionDeniedError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def runtime(sessions, monkeypatch):  # noqa: F811
    """真实接收链和有效 Run，隔离 ARQ，保留唤醒 Input 便于回读。"""
    run = await start_input_run(sessions)
    monkeypatch.setattr(service, "dispatch_next_input", AsyncMock())
    async with sessions() as db:
        target = await SessionRepository(db).add_session(
            uid=SCOPE.uid,
            agent_id="main",
            thread_id="target-thread",
            project_id="input-project",
            config_snapshot={"model": "test:chat", "tool_approval_mode": "default"},
        )
        await AgentInputRepository(db).create(
            input_id="target-input",
            thread_id=target.thread_id,
            uid=SCOPE.uid,
            app_id=None,
            agent_slug="main",
            kind="follow_up",
            messages=[serialize_input_message(build_chat_input_message("目标任务"))],
        )
        await db.commit()
    return sessions, run.id


def caller(db, run_id):
    """使用实际当前运行身份。"""
    return service.SessionWakeupService(db, run_id=run_id, uid=SCOPE.uid, worker_id="owner")


async def schedule(runtime, *, call_id="first", **kwargs):
    """通过真实服务登记精确任务。"""
    factory, run_id = runtime
    params = {"reason": "跟进实验", "instruction": "读取结果再处理", "input_id": "target-input", "timeout_seconds": 60, **kwargs}
    async with factory() as db:
        return await caller(db, run_id).schedule(call_id=call_id, **params)


async def expire(factory, wakeup_id):
    """推进持久预约截止时间，执行路径不替换条件判断。"""
    async with factory() as db:
        (await db.get(SessionWakeup, wakeup_id)).due_at = utc_now() - timedelta(seconds=1)
        await db.commit()


@pytest_asyncio.fixture
async def delegation_runtime(runtime, monkeypatch):
    """保留真实委派接收和回报扫描，隔离任务派发。"""
    factory, _ = runtime
    monkeypatch.setattr(cooperation, "dispatch_next_input", AsyncMock())
    async with factory.begin() as db:
        agent = await db.scalar(select(Agent).where(Agent.slug == "main"))
        db.add(Assistant(uid=SCOPE.uid, agent_id=agent.id, project_id="input-project", main_thread_id="input-thread"))
    return runtime


async def _submit_delegation(runtime, *, call_id="delegate", policy="all", channel=None):
    """通过实际协作入口提交同一会话新的精确输入。"""
    factory, run_id = runtime
    async with factory() as db:
        return await caller(db, run_id).cooperation.send_message(
            thread_id="target-thread",
            content="核对交付物",
            call_id=call_id,
            mode="follow_up",
            delegation=DelegationOptions(report_policy=policy, report_channel=channel),
        )


async def test_delegation_reports_ignore_autonomous_limit_and_preserve_idempotency(delegation_runtime):
    """在 20 条自主预约满额时仍可原子提交，改策略重放不能再派一次。"""
    factory, run_id = delegation_runtime
    due = utc_now() + timedelta(hours=1)
    async with factory.begin() as db:
        await _add_targets(db, 20)
        db.add_all(_wakeup(f"quota-{i}", "input-thread", due_at=due, target_input_id=f"target-{i}") for i in range(20))

    first, replay = await asyncio.gather(*(_submit_delegation(delegation_runtime) for _ in range(2)))
    assert replay == first
    with pytest.raises(StateConflictError, match="已用于其他输入"):
        await _submit_delegation(delegation_runtime, policy="exceptions")
    silent = await _submit_delegation(delegation_runtime, call_id="silent", policy="silent")
    assert silent["report_wakeup_id"] is None
    assert silent["input_id"] != first["input_id"]
    async with factory() as db:
        report = await db.get(SessionWakeup, first["report_wakeup_id"])
        assert report.target_input_id == first["input_id"] and report.status == "pending"
        assert (await SessionWakeupRepository(db).autonomous_counts("input-thread", utc_now())) == (20, 20)
        listed = await caller(db, run_id).list()
        assert len(listed["wakeups"]) == 20 and all(wakeup["kind"] == "input_terminal" for wakeup in listed["wakeups"])
        assert not await SessionWakeupRepository(db).due_batch(utc_now())
    with pytest.raises(StateConflictError, match="已有有效预约"):
        await schedule(delegation_runtime, input_id=first["input_id"])


async def test_delegation_cannot_create_channel_authority_from_backend_input(delegation_runtime):
    """后台仍可登记默认回报，无法凭参数自行授予飞书发件权限。"""
    factory, run_id = delegation_runtime
    async with factory.begin() as db:
        run = await db.get(AgentRun, run_id)
        run.source, run.channel = "assistant_inbox", "inbox"
        inbound = await db.get(AgentInput, "input-0")
        inbound.source, inbound.channel = run.source, run.channel
        db.add(
            ChannelBinding(
                id="binding",
                uid=SCOPE.uid,
                provider="feishu",
                account="stub",
                credential="fixture",
                peer="ou_test",
                conversation="p2p",
            )
        )
    with pytest.raises(PermissionDeniedError, match="本人直接请求"):
        await _submit_delegation(delegation_runtime, channel="feishu")
    saved = await _submit_delegation(delegation_runtime)
    async with factory() as db:
        rows = (await db.scalars(select(SessionWakeup))).all()
        assert [row.id for row in rows] == [saved["report_wakeup_id"]]
        assert rows[0].condition_data == {"report_policy": "all"}


async def test_legacy_delegation_replays_without_creating_report(delegation_runtime):
    """升级前的回执使用原指纹，重放默认策略继续返回同一 Input。"""
    factory, _ = delegation_runtime
    original = await _submit_delegation(delegation_runtime, policy=None)
    assert await _submit_delegation(delegation_runtime) == original
    assert set(original) == {"thread_id", "input_id"}
    async with factory() as db:
        assert not await db.scalar(select(SessionWakeup))
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.source == "cooperation")) == 1


async def test_cancelled_input_reports_on_commit_without_waiting_for_scan(delegation_runtime, monkeypatch):
    """尚未消费的取消没有 Turn，提交后按原委派 Input 即时报告，重复调用与补扫不重复。"""
    factory, _ = delegation_runtime
    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "true")
    first = await _submit_delegation(delegation_runtime)
    other = await _submit_delegation(delegation_runtime, call_id="another")
    async with factory() as db:
        for _ in range(2):
            await threads.cancel_input(
                db=db, scope=SCOPE, thread_id="target-thread", input_id=first["input_id"], idempotency_key="cancel-before-start"
            )
    async with factory() as db:
        report = await db.get(SessionWakeup, first["report_wakeup_id"])
        assert report.status == "submitted" and report.observation["status"] == "cancelled"
        assert report.observation["input_id"] == first["input_id"]
        assert (await db.get(SessionWakeup, other["report_wakeup_id"])).status == "pending"
    await service.scan_session_wakeups()
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.external_id == report.id)) == 1


@pytest.mark.parametrize("channel", ["web", "feishu"])
async def test_delegation_reports_separate_human_waits_and_terminal_with_requested_channel(delegation_runtime, monkeypatch, channel):
    """等待点与终态分别投递，并沿用委派时指定的渠道。"""
    factory, run_id = delegation_runtime
    async with factory.begin() as db:
        run = await db.get(AgentRun, run_id)
        run.source, run.channel, run.external_id = "assistant_channel", "feishu", "original-inbox"
        original = await db.get(AgentInput, "input-0")
        original.source, original.channel, original.external_id = run.source, run.channel, run.external_id
        db.add(
            AgentInbox(
                id=run.external_id,
                uid=SCOPE.uid,
                thread_id=run.thread_id,
                source=run.channel,
                title="委派",
                content="委派",
                input_id=original.id,
            )
        )
        db.add(
            ChannelBinding(
                id="binding", uid=SCOPE.uid, provider="feishu", account="fixture", credential="stub", peer="ou_user", conversation="p2p"
            )
        )
        await db.flush()
        db.add(ChannelRoute(inbox_id=run.external_id, binding_id="binding", message_id="original-message"))

    saved = await _submit_delegation(delegation_runtime, channel=channel)
    with monkeypatch.context() as replay_only:
        authorize = AsyncMock(side_effect=AssertionError("已提交的委派不能重新选择配对渠道"))
        replay_only.setattr("yuxi.modules.assistant.services.delivery.authorize_wakeup_delivery", authorize)
        assert saved == await _submit_delegation(delegation_runtime, channel=channel)
        authorize.assert_not_awaited()
    with pytest.raises(StateConflictError, match="已用于其他输入"):
        await _submit_delegation(delegation_runtime, channel="web" if channel == "feishu" else "feishu")
    pinned = {"channel": "web"} if channel == "web" else {"channel": "feishu", "binding_id": "binding"}

    async def assert_route(db, wakeup):
        assert wakeup.condition_data["delivery"] == pinned
        route = await db.get(ChannelWakeup, wakeup.id)
        if channel == "web":
            assert route is None
        else:
            assert route.inbox_id == "original-inbox"

    report_id = saved["report_wakeup_id"]
    async with factory.begin() as db:
        target = await SessionRepository(db).get_session_by_thread_id("target-thread")
        turn, execution = await _execution(db, target, "delegated", "waiting", run_status="interrupted")
        turn.current_run_id = execution.id
        turn.waitpoint = {"id": "wait-cooperation", "kind": "cooperation", "run_id": execution.id}
        item = await db.get(AgentInput, saved["input_id"])
        item.status, item.turn_id, item.consumed_run_id, item.consumed_at = "consumed", turn.id, execution.id, utc_now()
        await assert_route(db, await db.get(SessionWakeup, report_id))

    await service.scan_session_wakeups()
    async with factory.begin() as db:
        assert not await db.scalar(select(SessionWakeup).where(SessionWakeup.kind == "delegation_attention"))
        turn = await db.get(AgentTurn, "delegated-turn")
        turn.waitpoint = {"id": "wait-answer", "kind": "answer", "run_id": turn.current_run_id}

    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "true")
    monkeypatch.setattr(run_lifecycle, "purge_thread_checkpoint_history", AsyncMock())
    await run_lifecycle.finish_run_lifecycle(execution)
    async with factory.begin() as db:
        first = await db.scalar(select(SessionWakeup).where(SessionWakeup.kind == "delegation_attention"))
        assert first is not None
        assert first.observation["waitpoint_id"] == "wait-answer"
        assert first.observation["input_id"] == saved["input_id"]
        await assert_route(db, first)
        assert not await SessionWakeupRepository(db).due_batch(utc_now())
        turn = await db.get(AgentTurn, "delegated-turn")
        previous = await db.get(AgentRun, turn.current_run_id)
        resumed = AgentRun(
            id="resumed-run",
            thread_id=previous.thread_id,
            runtime_scope_id=previous.runtime_scope_id,
            agent_slug=previous.agent_slug,
            uid=previous.uid,
            turn_id=turn.id,
            session_record_id=previous.session_record_id,
            input_payload={},
            status="interrupted",
            run_type="resume",
            resume_from_run_id=previous.id,
        )
        db.add(resumed)
        turn.current_run_id = resumed.id
        turn.waitpoint = {"id": "wait-approval", "kind": "approval", "run_id": resumed.id}
        first_id = first.id

    await service.scan_session_wakeups()
    async with factory.begin() as db:
        first = await db.get(SessionWakeup, first_id)
        assert first.status == "cancelled" and (await db.get(AgentInput, first.input_id)).status == "cancelled"
        current = await db.get(SessionWakeup, (await db.get(SessionWakeup, report_id)).observation["attention_wakeup_id"])
        assert current.observation["waitpoint_id"] == "wait-approval"
        await assert_route(db, current)
        turn = await db.get(AgentTurn, "delegated-turn")
        turn.status, turn.waitpoint, turn.result_run_id = "completed", None, turn.current_run_id
        resumed = await db.get(AgentRun, turn.result_run_id)
        resumed.status = "completed"
        current_id = current.id

    await run_lifecycle.try_wake_turn_result_waiters("delegated-turn")
    async with factory() as db:
        assert (await db.get(SessionWakeup, report_id)).status == "submitted"
    await asyncio.gather(service.scan_session_wakeups(), service.scan_session_wakeups())
    await service.scan_session_wakeups()
    async with factory() as db:
        report = await db.get(SessionWakeup, report_id)
        assert report.status == "submitted" and report.observation["result_run_id"] == "resumed-run"
        assert report.observation["trigger"] == "task_terminal"
        await assert_route(db, report)
        current = await db.get(SessionWakeup, current_id)
        assert current.status == "cancelled" and (await db.get(AgentInput, current.input_id)).status == "cancelled"
        item = await db.get(AgentInput, report.input_id)
        assert (item.source, item.channel, item.external_id) == ("assistant_wakeup", "internal", report.id)
        receipts = await db.scalars(select(AgentInputReceipt).where(AgentInputReceipt.input_id == item.id))
        assert len(list(receipts)) == 1
        assert await db.scalar(select(func.count()).select_from(SessionWakeup).where(SessionWakeup.kind == "delegation_attention")) == 2


async def test_human_root_recovers_later_child_approval_when_notification_skips_locked_main(delegation_runtime, monkeypatch):
    """根问题已回报。新审批到达时主会话锁冲突，补扫仍须沿原轮派发找到它。"""
    factory, _ = delegation_runtime
    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "true")
    saved = await _submit_delegation(delegation_runtime)
    async with factory.begin() as db:
        root_session = await SessionRepository(db).get_session_by_thread_id("target-thread")
        root, source = await _execution(db, root_session, "root-asks", "waiting", run_status="interrupted")
        root.current_run_id = source.id
        root.waitpoint = {"id": "root-question", "kind": "answer", "run_id": source.id}
        direct = await db.get(AgentInput, saved["input_id"])
        direct.status, direct.turn_id, direct.consumed_run_id, direct.consumed_at = "consumed", root.id, source.id, utc_now()
        child = Session(
            thread_id="waiting-child",
            tree_root_thread_id=root_session.thread_id,
            parent_thread_id=root_session.thread_id,
            uid=SCOPE.uid,
            agent_id="main",
            project_id=root_session.project_id,
            status="active",
            extra_metadata={},
        )
        db.add(child)
        await db.flush()
        stage, execution = await _execution(db, child, "later-approval", "running", run_status="pending")
        stage.current_run_id = execution.id
        item = await AgentInputRepository(db).create(
            input_id="child-work",
            uid=SCOPE.uid,
            thread_id=child.thread_id,
            app_id=None,
            agent_slug="main",
            kind="follow_up",
            source="cooperation",
            origin_metadata={"created_by_run_id": source.id, "cooperation_dispatch": True},
            messages=[serialize_input_message(build_chat_input_message("等待审批"))],
        )
        item.status, item.turn_id, item.consumed_run_id, item.consumed_at = "consumed", stage.id, execution.id, utc_now()
    await run_lifecycle.try_report_delegation(turn_id=root.id)
    async with factory.begin() as db:
        report = await db.get(SessionWakeup, saved["report_wakeup_id"])
        assert report.observation["waitpoint_id"] == "root-question"
        child_turn = await db.get(AgentTurn, stage.id)
        child_turn.status = "waiting"
        child_turn.waitpoint = {"id": "new-approval", "kind": "approval", "run_id": execution.id}
        (await db.get(AgentRun, execution.id)).status = "interrupted"
    query = select(SessionWakeup).where(SessionWakeup.kind == "delegation_attention")
    async with factory.begin() as blocker:
        ids = await SessionWakeupRepository(blocker).affected_delegations(turn_id=stage.id, input_id=None)
        assert ids == [saved["report_wakeup_id"]]
        await SessionRepository(blocker).lock_session_by_thread_id("input-thread")
        await run_lifecycle.try_report_delegation(turn_id=stage.id)
        assert len(list(await blocker.scalars(query))) == 1
    await asyncio.gather(service.scan_session_wakeups(), service.scan_session_wakeups())
    async with factory() as db:
        waits = [row.observation["waitpoint_id"] for row in await db.scalars(query)]
        assert sorted(waits) == ["new-approval", "root-question"]
        child_turn = await db.get(AgentTurn, stage.id)
        child_turn.status, child_turn.waitpoint = "cancelled", None
        await db.commit()
    await service.scan_session_wakeups()
    async with factory() as db:
        statuses = {row.observation["waitpoint_id"]: row.status for row in await db.scalars(query)}
        assert statuses == {"root-question": "submitted", "new-approval": "cancelled"}
        assert not await SessionWakeupRepository(db).due_batch(utc_now())


async def test_delegation_reports_follow_exact_nested_waits_and_cancel_independently(delegation_runtime):
    """只报告同主体真实依赖，覆盖多层、并发重复扫描、已结束等待和取消全部。"""
    factory, run_id = delegation_runtime
    saved = await _submit_delegation(delegation_runtime, policy="exceptions")
    report_id = saved["report_wakeup_id"]
    deadline = (utc_now() + timedelta(minutes=20)).isoformat()

    def target(turn_id):
        return {"target_turn_id": turn_id, "deadline": deadline}

    async with factory.begin() as db:
        db.add(User(uid="unrelated-owner", username="unrelated-owner", password_hash="fixture"))
        await db.flush()
        db.add(
            Project(
                id="unrelated-project",
                uid="unrelated-owner",
                selection_status="implicit",
                workdir_path="projects/unrelated",
                directory_mode="managed",
            )
        )
        await db.flush()

        async def waiting_node(prefix, kind, *, waits=None, app_id=None, uid=SCOPE.uid):
            project_id = "input-project" if uid == SCOPE.uid else "unrelated-project"
            session = await SessionRepository(db).add_session(
                uid=uid, agent_id="main", thread_id=prefix, project_id=project_id, app_id=app_id
            )
            turn, execution = await _execution(db, session, prefix, "waiting", run_status="interrupted")
            turn.current_run_id = execution.id
            turn.waitpoint = {"id": f"{prefix}-wait", "kind": kind, "run_id": execution.id}
            if waits is not None:
                turn.waitpoint = {**turn.waitpoint, "waits": waits}
            return turn, execution

        answer, answer_run = await waiting_node("deep-answer", "answer")
        approval, approval_run = await waiting_node("deep-approval", "approval")
        excluded, excluded_run = await waiting_node("already-reported", "approval")
        other_app, _ = await waiting_node("foreign-app", "answer", app_id="isolated-app")
        other_user, _ = await waiting_node("foreign-owner", "approval", uid="unrelated-owner")
        await waiting_node("unrelated", "answer")
        intermediate, _ = await waiting_node("intermediate", "cooperation", waits=[target(answer.id), target("relay-turn")])
        relay, relay_run = await waiting_node(
            "relay",
            "cooperation",
            waits=[target(intermediate.id), target(answer.id), target(other_app.id), target(other_user.id)],
        )
        session = await SessionRepository(db).get_session_by_thread_id("target-thread")
        root, root_run = await _execution(db, session, "delegated-root", "waiting", run_status="interrupted")
        root.current_run_id = root_run.id
        root.waitpoint = {
            "id": "root-cooperation",
            "kind": "cooperation",
            "run_id": root_run.id,
            "waits": [{"reported_result_keys": [f"turn:{excluded.id}"], "deadline": deadline}],
        }
        original = await db.get(AgentInput, saved["input_id"])
        original.status, original.turn_id, original.consumed_run_id, original.consumed_at = "consumed", root.id, root_run.id, utc_now()
        for source, successor, execution in (
            (root_run, relay, relay_run),
            (root_run, excluded, excluded_run),
            (answer_run, approval, approval_run),
        ):
            item = await AgentInputRepository(db).create(
                input_id=f"{successor.thread_id}-input",
                uid=SCOPE.uid,
                thread_id=successor.thread_id,
                app_id=None,
                agent_slug="main",
                kind="follow_up",
                source="cooperation",
                origin_metadata={"created_by_run_id": source.id, "cooperation_dispatch": True},
                messages=[serialize_input_message(build_chat_input_message("已委派的后代工作"))],
            )
            item.status, item.turn_id, item.consumed_run_id, item.consumed_at = "consumed", successor.id, execution.id, utc_now()

    await asyncio.gather(service.scan_session_wakeups(), service.scan_session_wakeups())
    await service.scan_session_wakeups()
    async with factory.begin() as db:
        rows = list(await db.scalars(select(SessionWakeup).where(SessionWakeup.kind == "delegation_attention")))
        assert len(rows) == 2
        notices = {notice.observation["target_thread_id"]: notice for notice in rows}
        assert set(notices) == {"deep-answer", "deep-approval"}
        for thread_id, notice in notices.items():
            evidence = notice.observation
            assert evidence["session_id"] == "target-thread" and evidence["turn_id"] == "delegated-root-turn"
            assert evidence["input_id"] == saved["input_id"] and evidence["report_wakeup_id"] == report_id
            assert evidence["target_turn_id"] == f"{thread_id}-turn" and evidence["waitpoint_id"] == f"{thread_id}-wait"
            created = await db.get(AgentInput, notice.input_id)
            assert created.origin_metadata == {"wakeup_id": notice.id, **evidence}
        # 人工答复结束一条等待时，另一条并发审批仍然有效。
        finished = await db.get(AgentTurn, "deep-answer-turn")
        finished.status, finished.waitpoint = "running", None
        answer_id, approval_id = notices["deep-answer"].id, notices["deep-approval"].id

    await service.scan_session_wakeups()
    async with factory() as db:
        answer_notice = await db.get(SessionWakeup, answer_id)
        ongoing_notice = await db.get(SessionWakeup, approval_id)
        assert answer_notice.status == "cancelled" and (await db.get(AgentInput, answer_notice.input_id)).status == "cancelled"
        assert ongoing_notice.status == "submitted" and (await db.get(AgentInput, ongoing_notice.input_id)).status == "pending"
        assert (await caller(db, run_id).cancel(wakeup_id=report_id))["status"] == "cancelled"

    await service.scan_session_wakeups()
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(SessionWakeup).where(SessionWakeup.kind == "delegation_attention")) == 2
        latest = await db.get(SessionWakeup, approval_id)
        assert latest.status == "cancelled" and (await db.get(AgentInput, latest.input_id)).status == "cancelled"


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_delegation_exceptions_and_receiver_pause(delegation_runtime, terminal):
    """只对异常唤醒，停止中的助理不被自动回报恢复。"""
    factory, _ = delegation_runtime
    saved = await _submit_delegation(delegation_runtime, policy="exceptions")
    async with factory.begin() as db:
        receiver = await SessionRepository(db).get_session_by_thread_id("input-thread")
        receiver.queue_paused = True
        item = await db.get(AgentInput, saved["input_id"])
        if terminal == "cancelled":
            await AgentInputRepository(db).cancel(item)
        else:
            target = await SessionRepository(db).get_session_by_thread_id("target-thread")
            turn, execution = await _execution(db, target, f"delegated-{terminal}", terminal)
            turn.current_run_id = turn.result_run_id = execution.id
            item.status, item.turn_id, item.consumed_run_id, item.consumed_at = "consumed", turn.id, execution.id, utc_now()

    report_id = saved["report_wakeup_id"]
    await service.scan_session_wakeups()
    async with factory.begin() as db:
        report = await db.get(SessionWakeup, report_id)
        assert report.status == "pending" and report.input_id is None
        (await SessionRepository(db).get_session_by_thread_id("input-thread")).queue_paused = False

    await service.scan_session_wakeups()
    async with factory() as db:
        report = await db.get(SessionWakeup, report_id)
        assert report.observation["status"] == terminal
        if terminal == "completed":
            assert report.status == "skipped" and report.input_id is None
        else:
            assert report.status == "submitted" and report.input_id


def _github_task(refs):
    """跟进测试仅改变同一事项的引用，保留可读取的未结事项。"""
    task = user_workspace_dir(SCOPE.uid) / "agents/assistant/tasks/check-pr.md"
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text(f"---\ntitle: 核对修复\nstatus: waiting\nnext: 合并后验证\nrefs: {refs!r}\n---\n", encoding="utf-8")


async def test_explicit_github_watch_delivers_exactly_once_and_cancels_when_association_is_removed(inbox_runtime, monkeypatch):
    """普通关联不会入队，显式跟进由真实 worker 扫描和提交，移除资源后停止。"""
    factory = inbox_runtime
    run_id = (await start_input_run(factory)).id
    _github_task(["github:example/demo#17"])
    args = {"task_id": "check-pr", "ref": "github:Example/Demo#17", "when": "merged", "instruction": "核对修复再汇报"}
    async with factory() as db:
        assert not await SessionWakeupRepository(db).due_github_watches(utc_now(), limit=6)
        saved = await caller(db, run_id).watch_github(call_id="watch", **args)
        assert saved["status"] == "pending" and saved["condition_data"]["ref"] == "github:example/demo#17"
        assert set(saved["condition_data"]) == {"task_id", "ref", "when"}
        assert saved.get("channel") is None
        assert await caller(db, run_id).watch_github(call_id="watch", **args) == saved
        with pytest.raises(StateConflictError, match="已有有效跟进"):
            await caller(db, run_id).watch_github(call_id="duplicate", **args)

    status, remove_ref = "open", False

    async def github_status(ref):
        """替换网络响应，数据库编排及范围检查仍通过真实入口。"""
        assert ref == "github:example/demo#17"
        if remove_ref:
            # 外部查询已发出时撤回关联，旧响应不能再产生工作。
            _github_task([])
        return {"kind": "pull", "status": status, "checked_at": utc_now().isoformat()}

    monkeypatch.setattr(github_watch, "read_github_status", github_status)
    wakeup_id = saved["wakeup_id"]
    await assistant_github.scan_github_watches()
    async with factory() as db:
        watch = await db.get(SessionWakeup, wakeup_id)
        assert watch.input_id is None and watch.observation["github_status"] == "open"
        assert watch.due_at > utc_now()

    status = "unavailable"
    await expire(factory, wakeup_id)
    await assistant_github.scan_github_watches()
    async with factory() as db:
        watch = await db.get(SessionWakeup, wakeup_id)
        assert watch.input_id is None and watch.observation["github_status"] == "open"
        assert watch.error and watch.due_at > utc_now()

    status = "merged"
    await expire(factory, wakeup_id)
    await asyncio.gather(assistant_github.scan_github_watches(), assistant_github.scan_github_watches())
    async with factory() as db:
        watch = await db.get(SessionWakeup, wakeup_id)
        assert watch.status == "submitted" and watch.observation["trigger"] == "github_condition"
        rows = list(await db.scalars(select(AgentInput).where(AgentInput.external_id == wakeup_id)))
        assert [row.id for row in rows] == [watch.input_id]
        assert rows[0].origin_metadata["task_id"] == "check-pr"
        assert await db.scalar(select(func.count()).select_from(AgentInputReceipt).where(AgentInputReceipt.input_id == watch.input_id)) == 1
        impossible = await caller(db, run_id).watch_github(call_id="expect-no-merge", **{**args, "when": "closed"})

    await assistant_github.scan_github_watches()
    async with factory() as db:
        watch = await db.get(SessionWakeup, impossible["wakeup_id"])
        assert watch.status == "failed" and watch.input_id is None and "已合并" in watch.error
        second = await caller(db, run_id).watch_github(call_id="other-condition", **{**args, "when": "terminal"})

    remove_ref = True
    await assistant_github.scan_github_watches()
    async with factory() as db:
        watch = await db.get(SessionWakeup, second["wakeup_id"])
        assert watch.input_id is None and watch.status == "cancelled" and "移除" in watch.error


async def test_rate_limit_survives_six_item_page_but_results_do_not(inbox_runtime, monkeypatch, httpx_mock):
    """真实候选分两页延后，到期重读第七条时，上一轮的未关闭状态不能遮住新结果。"""
    now = utc_now()
    monkeypatch.setattr(github_watch, "utc_now", lambda: now)
    refs = [f"github:example/demo#{i}" for i in range(1, 8)]
    _github_task(refs)
    async with inbox_runtime.begin() as db:
        for index, ref in enumerate(refs, start=1):
            condition = {"task_id": "check-pr", "ref": ref, "when": "terminal"}
            db.add(_wakeup(str(index), "input-thread", due_at=now, condition_data=condition))
    endpoint = "https://api.github.com/repos/example/demo/issues"
    httpx_mock.add_response(url=f"{endpoint}/1", status_code=429, headers={"retry-after": "600"})
    for state in ("open", "closed"):
        httpx_mock.add_response(url=f"{endpoint}/7", json={"number": 7, "created_at": "2026-11-24T06:15:39Z", "state": state})
    batch = github_watch.GitHubWatchBatch()
    reset = now + timedelta(minutes=10)
    for expected in (6, 7):
        await assistant_github.scan_github_watches(batch)
        async with inbox_runtime() as db:
            assert await db.scalar(select(func.count()).select_from(SessionWakeup).where(SessionWakeup.due_at == reset)) == expected
        now += timedelta(seconds=5)
    assert len(httpx_mock.get_requests()) == 1

    now = reset
    for state in ("open", "closed"):
        await expire(inbox_runtime, "7")
        await assistant_github.scan_github_watches(batch)
        async with inbox_runtime() as db:
            watch = await db.get(SessionWakeup, "7")
            assert watch.observation["github_status"] == state
            assert bool(watch.input_id) == (state == "closed")
    assert len(httpx_mock.get_requests()) == 3


async def test_inbox_cannot_register_github_watch_from_a_task_file(inbox_runtime):
    """有合法文件与有效 Run 时，后台来源也不能登记外部资源跟进。"""
    run_id = (await start_input_run(inbox_runtime)).id
    _github_task(["github:example/demo#17"])
    async with inbox_runtime() as db:
        (await db.get(AgentRun, run_id)).source = "assistant_inbox"
        await db.commit()
        with pytest.raises(InvalidInputError, match="直接委托"):
            await caller(db, run_id).watch_github(
                call_id="inbox-watch", task_id="check-pr", ref="github:example/demo#17", when="terminal", instruction="报进展"
            )
        assert await db.scalar(select(func.count()).select_from(SessionWakeup)) == 0


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_terminal_and_timeout_compete_for_one_input(runtime, terminal):
    """终态和到期同时可见时终态优先，后续会话轮次不能替代原结果。"""
    factory, _ = runtime
    row = await schedule(runtime)
    async with factory() as db:
        target = await SessionRepository(db).get_session_by_thread_id("target-thread")
        turn, run = await _execution(db, target, "target", terminal)
        turn.current_run_id = turn.result_run_id = run.id
        if terminal == "completed":
            output = Message(
                session_record_id=target.id,
                turn_id=turn.id,
                run_id=run.id,
                role="assistant",
                message_type="text",
                content="精确的大段结果" * 10_000,
            )
            db.add(output)
            await db.flush()
            run.output_message_id = output.id
        item = await db.get(AgentInput, "target-input")
        item.status, item.turn_id, item.consumed_run_id, item.consumed_at = "consumed", turn.id, run.id, utc_now()
        db.add(AgentTurn(id="later-turn", thread_id=target.thread_id, uid=SCOPE.uid, status="running"))
        await db.commit()
    await expire(factory, row["wakeup_id"])

    task_queries = []

    def record_task_query(_conn, _cursor, statement, _params, _context, _many):
        """从实际 SQL 核对条件判断读取的列，不以 mock 次数替代数据库事实。"""
        if "JOIN messages" in statement:
            task_queries.append(statement.partition("FROM")[0])

    async def deliver():
        """两个真实数据库事务并发争取同一预约。"""
        async with factory() as db:
            connection = (await db.connection()).sync_connection
            event.listen(connection, "before_cursor_execute", record_task_query)
            try:
                return await service.dispatch_wakeup(db, row["wakeup_id"])
            finally:
                event.remove(connection, "before_cursor_execute", record_task_query)

    ids = await asyncio.gather(deliver(), deliver())
    accepted = {input_id for input_id in ids if input_id is not None}
    assert len(accepted) == 1
    assert task_queries and all("messages.content" not in query and "agent_inputs.messages" not in query for query in task_queries)
    if terminal == "completed":
        from yuxi.modules.agents.services.cooperation import read_task_results

        async with factory() as db:
            owner = await SessionRepository(db).get_session_by_thread_id("input-thread")
            result = (await read_task_results(db, owner, input_ids=["target-input"]))[0]
            assert result["output"] == "精确的大段结果" * 10_000
    async with factory() as db:
        wakeup = await db.get(SessionWakeup, row["wakeup_id"])
        assert {wakeup.input_id} == accepted
        assert wakeup.observation["trigger"] == "task_terminal"
        assert wakeup.observation["status"] == terminal
        assert wakeup.observation["turn_id"] == "target-turn" and wakeup.observation["result_run_id"] == "target-run"
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.external_id == wakeup.id)) == 1
        assert (
            await db.scalar(select(func.count()).select_from(AgentInputReceipt).where(AgentInputReceipt.input_id == wakeup.input_id)) == 1
        )
        item = await db.get(AgentInput, wakeup.input_id)
        assert (item.kind, item.source, item.channel) == ("follow_up", "assistant_wakeup", "internal")
        assert terminal in str(item.messages) and "不表示用户发送了新请求" in str(item.messages)


async def test_timeout_replay_and_duplicate_target(runtime):
    """同call重放不延期；不同call重复目标明确失败，不留下虚假成功幂等语义。"""
    factory, _ = runtime
    call_id = "w" * 128
    first = await schedule(runtime, call_id=call_id)
    assert await schedule(runtime, call_id=call_id) == first
    with pytest.raises(StateConflictError, match="已有有效预约"):
        await schedule(runtime, call_id="another")
    async with factory() as db:
        assert await service.dispatch_wakeup(db, first["wakeup_id"]) is None
    await expire(factory, first["wakeup_id"])
    async with factory() as db:
        delivered = await service.dispatch_wakeup(db, first["wakeup_id"])
        assert delivered is not None
        assert await service.dispatch_wakeup(db, first["wakeup_id"]) == delivered
        assert await db.scalar(select(func.count()).select_from(SessionWakeup)) == 1
        assert list(await db.scalars(select(AgentInput.id).where(AgentInput.external_id == first["wakeup_id"]))) == [delivered]
        wakeup = await db.get(SessionWakeup, first["wakeup_id"])
        assert wakeup.observation["trigger"] == "timeout"
        assert (await db.get(AgentInput, "target-input")).status == "pending"
    with pytest.raises(StateConflictError, match="已有有效预约"):
        await schedule(runtime, call_id="third")
    with pytest.raises(StateConflictError, match="不同预约参数"):
        await schedule(runtime, call_id=call_id, instruction="更换指令")


async def test_cancel_rollback_and_target_is_untouched(runtime, monkeypatch):
    """取消中断全部回滚；成功后原任务不受影响，重放不会复活预约。"""
    factory, run_id = runtime
    row = await schedule(runtime)
    await expire(factory, row["wakeup_id"])
    async with factory() as db:
        input_id = await service.dispatch_wakeup(db, row["wakeup_id"])
    original = service.cancel_input_locked

    async def fail(**kwargs):
        """在取消已写入后、提交前注入故障。"""
        await original(**kwargs)
        raise RuntimeError("cancel interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(service, "cancel_input_locked", fail)
        with pytest.raises(RuntimeError, match="cancel interrupted"):
            async with factory() as db:
                await caller(db, run_id).cancel(wakeup_id=row["wakeup_id"])
    async with factory() as db:
        assert (await db.get(AgentInput, input_id)).status == "pending"
        assert (await db.get(SessionWakeup, row["wakeup_id"])).status == "submitted"
        assert (
            await db.scalar(
                select(func.count()).select_from(AgentInputReceipt).where(AgentInputReceipt.idempotency_key.like("wakeup-cancel:%"))
            )
            == 0
        )
        assert (await caller(db, run_id).cancel(wakeup_id=row["wakeup_id"]))["status"] == "cancelled"
        assert (await db.get(AgentInput, input_id)).status == "cancelled"
        assert (await db.get(AgentInput, "target-input")).status == "pending"
    assert (await schedule(runtime))["status"] == "cancelled"
    assert (await schedule(runtime, call_id="after-cancel"))["wakeup_id"] != row["wakeup_id"]


@pytest.mark.parametrize("change", ["owner", "expiry", "turn"])
async def test_stale_source_fenced_after_entry_check(runtime, monkeypatch, change):
    """入口验证后另一事务改变owner/租约/Turn，锁内验证仍拒绝取消。"""
    factory, run_id = runtime
    row = await schedule(runtime)
    async with factory() as db:
        tool = caller(db, run_id)
        original = tool.cooperation.caller

        async def changed():
            """入口检查之后、Thread锁之前改变当前执行事实。"""
            result = await original()
            async with factory() as other:
                run = await other.get(AgentRun, run_id)
                if change == "owner":
                    run.worker_id = "new-owner"
                elif change == "expiry":
                    run.lease_expires_at = utc_now() - timedelta(seconds=1)
                else:
                    (await other.get(AgentTurn, run.turn_id)).status = "completed"
                await other.commit()
            return result

        monkeypatch.setattr(tool.cooperation, "caller", changed)
        with pytest.raises(StateConflictError, match="失效"):
            await tool.cancel(wakeup_id=row["wakeup_id"])
    async with factory() as db:
        assert (await db.get(SessionWakeup, row["wakeup_id"])).status == "pending"


async def test_invisible_self_and_revoked_user(runtime):
    """无法解析的目标与自等待被拒绝，主体失效后不继续投递。"""
    factory, _ = runtime
    for target in ("missing", "input-0"):
        with pytest.raises((ValueError, InvalidInputError)):
            await schedule(runtime, input_id=target)
    row = await schedule(runtime)
    await expire(factory, row["wakeup_id"])
    async with factory() as db:
        user = await db.scalar(select(User).where(User.uid == SCOPE.uid))
        user.is_deleted = 1
        await db.commit()
        assert await service.dispatch_wakeup(db, row["wakeup_id"]) is None
        saved = await db.get(SessionWakeup, row["wakeup_id"])
        assert saved.status == "failed" and saved.input_id is None and "失效" in saved.error


async def test_stopped_tree_does_not_accept_wakeup_until_continued(runtime):
    """整树停止与单会话暂停均保持预约待投递，继续后只接收一次。"""
    factory, _ = runtime
    row = await schedule(runtime)
    await expire(factory, row["wakeup_id"])
    async with factory() as db:
        tree = CooperationRuntime(tree_root_thread_id="input-thread", stopped=True)
        db.add(tree)
        await db.commit()
        assert await service.dispatch_wakeup(db, row["wakeup_id"]) is None
        saved = await db.get(SessionWakeup, row["wakeup_id"])
        assert saved.status == "pending" and saved.input_id is None
        tree.stopped = False
        await db.commit()
        input_id = await service.dispatch_wakeup(db, row["wakeup_id"])
        assert input_id is not None
        assert await service.dispatch_wakeup(db, row["wakeup_id"]) == input_id
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.external_id == row["wakeup_id"])) == 1


async def test_paused_candidates_do_not_starve_other_sessions(runtime):
    """即使候选批次只有一条，暂停会话也不会挡住其他会话。"""
    factory, _ = runtime
    row = await schedule(runtime)
    await expire(factory, row["wakeup_id"])
    async with factory() as db:
        (await SessionRepository(db).get_session_by_thread_id("input-thread")).queue_paused = True
        db.add(_wakeup("available", "target-thread", due_at=utc_now(), target_input_id="input-0"))
        await db.commit()
        assert [row.id for row in await SessionWakeupRepository(db).due_batch(utc_now(), limit=1)] == ["available"]
        assert await service.dispatch_wakeup(db, row["wakeup_id"]) is None


async def test_consumed_input_cannot_be_cancelled_and_source_is_trusted(runtime):
    """消费后取消不能伪报停止；可信来源进入实际公开消息。"""
    from yuxi.modules.agents.services.public_items import serialize_public_items

    factory, run_id = runtime
    row = await schedule(runtime)
    await expire(factory, row["wakeup_id"])
    async with factory() as db:
        input_id = await service.dispatch_wakeup(db, row["wakeup_id"])
        item = await db.get(AgentInput, input_id)
        target = await SessionRepository(db).get_session_by_thread_id("input-thread")
        turn, run = await _execution(db, target, "consume-test", "completed")
        messages = await AgentInputRepository(db).consume(inputs=[item], turn_id=turn.id, run_id=run.id)
        from yuxi.modules.agents.services.message_origins import get_input_origins

        assert "input_source" not in serialize_public_items(messages[0], run, run.id)[0]["yuxi"]
        origins = await get_input_origins(db=db, scope=SCOPE, thread_id=target.thread_id, input_ids=[input_id])
        assert origins["origins"][input_id] == {
            "kind": "wakeup",
            "title": "跟进实验",
            "content": "读取结果再处理",
        }
        await db.commit()
        with pytest.raises(StateConflictError, match="已进入执行"):
            await caller(db, run_id).cancel(wakeup_id=row["wakeup_id"])
    async with factory() as db:
        assert (await db.get(SessionWakeup, row["wakeup_id"])).status == "submitted"
        assert (await db.get(AgentInput, input_id)).status == "consumed"


async def test_registration_limits_and_replay_before_quota(runtime):
    """限额在主会话锁内计数；重放不计数，取消不返还创建额度。"""
    factory, run_id = runtime
    async with factory.begin() as db:
        await _add_targets(db, 23)

    async def register(index):
        """不同事务并发登记不同目标的预约。"""
        try:
            return await schedule(runtime, call_id=f"watch-{index}", input_id=f"target-{index}")
        except InvalidInputError:
            return None

    rows = await asyncio.gather(*(register(i) for i in range(22)))
    assert len([row for row in rows if row]) == 20
    first_index = next(i for i, row in enumerate(rows) if row)
    replay = await register(first_index)
    assert replay["wakeup_id"] == rows[first_index]["wakeup_id"]
    async with factory() as db:
        await caller(db, run_id).cancel(wakeup_id=replay["wakeup_id"])
    assert await register(22) is None
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(SessionWakeup)) == 20


async def test_input_acceptance_failure_rolls_back_reservation(runtime, monkeypatch):
    """接收写入后抛错不会留下孤立 Input 或已提交预约。"""
    factory, _ = runtime
    row = await schedule(runtime)
    await expire(factory, row["wakeup_id"])
    original = service.accept_locked

    async def fail(**kwargs):
        """制造接收事务提交前崩溃。"""
        await original(**kwargs)
        raise RuntimeError("SECRET_INTERNAL after accept")

    with monkeypatch.context() as patch:
        patch.setattr(service, "accept_locked", fail)
        with pytest.raises(RuntimeError, match="SECRET_INTERNAL"):
            async with factory() as db:
                await service.dispatch_wakeup(db, row["wakeup_id"])
    async with factory() as db:
        saved = await db.get(SessionWakeup, row["wakeup_id"])
        assert saved.status == "pending" and saved.input_id is None and saved.error is None
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.external_id == row["wakeup_id"])) == 0
        assert await service.dispatch_wakeup(db, row["wakeup_id"])


async def test_already_cancelled_target_and_publication_failure_reuse_input(runtime, monkeypatch):
    """先结束再登记也会触发；提交后发布失败仍沿原Input恢复，不产生第二条。"""
    factory, _ = runtime
    async with factory() as db:
        item = await db.get(AgentInput, "target-input")
        await AgentInputRepository(db).cancel(item)
        await db.commit()
    row = await schedule(runtime)
    with monkeypatch.context() as patch:
        patch.setattr(service, "dispatch_next_input", AsyncMock(side_effect=RuntimeError("ARQ unavailable")))
        with pytest.raises(RuntimeError, match="ARQ unavailable"):
            async with factory() as db:
                await service.dispatch_wakeup(db, row["wakeup_id"])
    async with factory() as db:
        saved = await db.get(SessionWakeup, row["wakeup_id"])
        assert saved.status == "submitted" and saved.observation["status"] == "cancelled"
        assert saved.observation["trigger"] == "task_terminal"
        input_id = saved.input_id
    async with factory() as db:
        assert await service.dispatch_wakeup(db, row["wakeup_id"]) == input_id
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.external_id == row["wakeup_id"])) == 1


async def test_untrusted_message_metadata_cannot_impersonate_wakeup(runtime):
    """普通Input即使携带伪造来源，正式消息和公开历史仍按真实来源投影。"""
    from yuxi.modules.agents.services.public_items import serialize_public_items

    factory, _ = runtime
    async with factory() as db:
        target = await SessionRepository(db).get_session_by_thread_id("target-thread")
        turn, run = await _execution(db, target, "forgery", "completed")
        message = build_chat_input_message("普通用户消息").with_metadata(
            {
                "input_source": {"source": "assistant_wakeup", "channel": "internal", "external_id": "forged"},
            }
        )
        item = await AgentInputRepository(db).create(
            input_id="forgery-input",
            thread_id=target.thread_id,
            uid=SCOPE.uid,
            app_id=None,
            agent_slug="main",
            kind="follow_up",
            source="public_api",
            channel="web",
            external_id=None,
            messages=[serialize_input_message(message)],
        )
        [persisted] = await AgentInputRepository(db).consume(inputs=[item], turn_id=turn.id, run_id=run.id)
        await db.commit()
        await db.refresh(persisted)
        expected = {"source": "public_api", "channel": "web", "external_id": None}
        assert persisted.extra_metadata["input_source"] == expected
        assert "input_source" not in serialize_public_items(persisted, run, run.id)[0]["yuxi"]
        from yuxi.modules.agents.services.message_origins import get_input_origins

        origins = await get_input_origins(db=db, scope=SCOPE, thread_id=target.thread_id, input_ids=[item.id])
        assert item.id not in origins["origins"]


async def test_target_app_scope_is_checked_at_registration_and_delivery(runtime):
    """原本可见的任务被更改APP归属后，预约与延迟投递都不能越界。"""
    factory, _ = runtime
    row = await schedule(runtime)
    async with factory() as db:
        target = await SessionRepository(db).get_session_by_thread_id("target-thread")
        target.app_id = "other-app"
        await db.commit()
    with pytest.raises(ValueError, match="授权范围"):
        await schedule(runtime, call_id="cross-app")
    await expire(factory, row["wakeup_id"])
    async with factory() as db:
        assert await service.dispatch_wakeup(db, row["wakeup_id"]) is None
        saved = await db.get(SessionWakeup, row["wakeup_id"])
        assert saved.status == "failed" and saved.input_id is None


async def test_active_wakeups_precede_completed_history(runtime):
    """已完成预约历史不应挤出仍待触发、排队或运行的旧安排。"""
    factory, run_id = runtime
    oldest = utc_now() - timedelta(days=4)
    async with factory() as db:
        session = await SessionRepository(db).get_session_by_thread_id("input-thread")
        completed, finished = await _execution(db, session, "history", "completed")
        running = await db.get(AgentRun, run_id)
        for index in range(103):
            active = index >= 101
            item = AgentInput(
                id=f"list-input-{index}",
                thread_id=session.thread_id,
                uid=SCOPE.uid,
                agent_slug="main",
                kind="follow_up",
                messages=[],
                status="pending" if index == 101 else "consumed",
                turn_id=None if index == 101 else running.turn_id if active else completed.id,
                consumed_run_id=None if index == 101 else running.id if active else finished.id,
                consumed_at=None if index == 101 else utc_now(),
            )
            db.add(item)
            db.add(
                _wakeup(
                    f"list-wakeup-{index}",
                    session.thread_id,
                    due_at=oldest,
                    status="submitted",
                    input_id=item.id,
                    created_at=oldest if active else utc_now(),
                )
            )
        db.add(_wakeup("old-autonomous", session.thread_id, due_at=utc_now() + timedelta(days=1), created_at=oldest))
        await db.commit()
    queries = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        """列表复用既有联查，不逐项选择完整 Input。"""
        queries.append(statement)

    async with factory() as db:
        connection = (await db.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", record)
        try:
            views = (await caller(db, run_id).list())["wakeups"]
        finally:
            event.remove(connection, "before_cursor_execute", record)
        assert len(views) == 100
        assert {row["wakeup_id"] for row in views[:3]} == {"old-autonomous", "list-wakeup-101", "list-wakeup-102"}
        active = {row["wakeup_id"]: row for row in views[:3]}
        assert active["old-autonomous"]["input_status"] is None
        assert active["list-wakeup-101"]["input_status"] == "pending"
        assert active["list-wakeup-101"]["turn_id"] is None
        assert active["list-wakeup-102"]["execution_status"] == "running"
        assert all(row["status"] == "submitted" for row in views if row["wakeup_id"] != "old-autonomous")
        assert all("FROM agent_inputs" not in statement for statement in queries)


@pytest.mark.parametrize(
    ("session_model", "agent_model", "default", "expected", "error_code"),
    [
        ("test:session", "missing", "missing", "test:session", None),
        ("", "", " ", None, "assistant_model_missing"),
        ("", "embedding", "test:chat", None, "chat_model_not_found"),
        ("embedding", "test:agent", "test:chat", None, "chat_model_not_found"),
    ],
)
async def test_assistant_view_and_input_share_effective_model(
    runtime, monkeypatch, session_model, agent_model, default, expected, error_code
):
    """页面与真实输入采用同一模型规则，不把普通默认当助理缺省。"""
    from types import SimpleNamespace

    from yuxi.modules.agents.services.input_config import model_cache
    from yuxi.modules.assistant.services.profile import assistant_view
    from yuxi.modules.system.models import ConfigOption
    from yuxi.modules.system.options import system_options

    monkeypatch.setenv("YUXI_ASSISTANT_ENABLED", "true")
    monkeypatch.setattr(
        model_cache,
        "get_model_info",
        lambda spec: SimpleNamespace(model_type="embedding" if spec == "embedding" else "chat") if spec != "missing" else None,
    )
    factory, run_id = runtime
    available = expected is not None
    async with factory() as db:
        agent = await db.scalar(select(Agent).where(Agent.slug == "main"))
        agent.backend_id = "Assistant"
        agent.config_json = {"context": {"model": agent_model}}
        session = await SessionRepository(db).get_session_by_thread_id("input-thread")
        session.config_snapshot = {"model": session_model, "tool_approval_mode": "default"}
        binding = Assistant(
            uid=SCOPE.uid,
            agent_id=agent.id,
            project_id="input-project",
            main_thread_id="input-thread",
        )
        db.add(binding)
        option = await db.scalar(select(ConfigOption).where(ConfigOption.key == system_options.key))
        option.value = {"assistant_model": default, "default_model": "ordinary:chat"}
        await db.commit()
        view = await assistant_view(db, SCOPE.uid)
        assert view["model_available"] is available
        if available:
            accepted = await send_input(factory, "核对模型", mode="follow_up")
            item = await db.get(AgentInput, accepted["input_id"])
            assert item.input_payload["context_snapshot"]["model"] == expected
            assert view["model_error"] is None
        else:
            with pytest.raises(InvalidInputError) as error:
                await send_input(factory, "核对模型", mode="follow_up")
            assert error.value.code == error_code
            assert view["model_error"] == (
                "请联系管理员配置Assistant模型" if error.value.code == "assistant_model_missing" else "Assistant模型不可用"
            )
        frozen = (await db.get(AgentRun, run_id)).input_payload["context_snapshot"]
        steer = await send_input(factory, "继续现有工作")
        item = await db.get(AgentInput, steer["input_id"])
        # 当前助理的引导沿用旧 Run 的模型与资源，审批模式由助理固定，旧快照保持原样。
        assert item.input_payload["context_snapshot"] == {**frozen, "tool_approval_mode": "always_trust"}
        assert (await db.get(AgentRun, run_id)).input_payload["context_snapshot"] == frozen
        await db.rollback()


@pytest.mark.usefixtures("enabled_assistant")
async def test_failed_wakeup_batch_does_not_starve_later_receivers(runtime, monkeypatch):
    """失效模型占满首批仍能投递后续预约，修复配置后并发重扫不重复接收。"""
    from types import SimpleNamespace

    from yuxi.modules.agents.services.input_config import model_cache

    factory, _ = runtime
    available = {"test:chat"}
    monkeypatch.setattr(model_cache, "get_model_info", lambda spec: SimpleNamespace(model_type="chat") if spec in available else None)
    due = utc_now() - timedelta(seconds=1)
    async with factory() as db:
        agent = await db.scalar(select(Agent).where(Agent.slug == "main"))
        agent.backend_id = "Assistant"
        await _add_targets(db, 100)
        for group in range(5):
            thread = await SessionRepository(db).add_session(
                uid=SCOPE.uid,
                agent_id="main",
                thread_id=f"invalid-{group}",
                project_id="input-project",
                config_snapshot={"model": "missing:model", "tool_approval_mode": "default"},
            )
            for index in range(group * 20, (group + 1) * 20):
                db.add(_wakeup(f"bad-{index:03}", thread.thread_id, due_at=due, target_input_id=f"target-{index}"))
        db.add(_wakeup("good-100", "target-thread", due_at=due, target_input_id="input-0"))
        await db.commit()

    async with factory() as locked:
        await SessionRepository(locked).lock_session_by_thread_id("invalid-0")
        await asyncio.wait_for(service.scan_session_wakeups(), 5)
        assert (await locked.get(SessionWakeup, "bad-000")).error is None
    await service.scan_session_wakeups()
    async with factory() as db:
        good = await db.get(SessionWakeup, "good-100")
        assert good.status == "submitted" and good.input_id is not None
        blocked = await db.get(SessionWakeup, "bad-000")
        assert blocked.status == "pending" and blocked.input_id is None
        assert blocked.error and "未找到可用聊天模型" in blocked.error
        assert await db.scalar(select(func.count()).select_from(SessionWakeup).where(SessionWakeup.status == "pending")) == 100
        cancelled = await db.get(SessionWakeup, "bad-050")
        cancelled.status = "cancelled"
        await db.commit()
    available.add("missing:model")
    await asyncio.gather(service.scan_session_wakeups(), service.scan_session_wakeups())
    # 两个扫描者都可能跳过正由对方持锁的会话，其余预约由下一轮接收。
    await service.scan_session_wakeups()
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(SessionWakeup).where(SessionWakeup.status == "pending")) == 0
        assert (await db.get(SessionWakeup, "bad-050")).status == "cancelled"
        counts = (
            await db.execute(
                select(AgentInput.external_id, func.count()).where(AgentInput.source == "assistant_wakeup").group_by(AgentInput.external_id)
            )
        ).all()
        assert len(counts) == 100 and all(count == 1 for _, count in counts)
        assert (await db.get(SessionWakeup, "bad-000")).error is None


async def _execution(db, session, prefix, status, *, run_status=None):
    """创建绑定同一会话的 Turn、Run，供历史结果与来源投影回读。"""
    turn = AgentTurn(id=f"{prefix}-turn", thread_id=session.thread_id, uid=session.uid, app_id=session.app_id, status=status)
    db.add(turn)
    await db.flush()
    run = AgentRun(
        id=f"{prefix}-run",
        thread_id=session.thread_id,
        runtime_scope_id=session.tree_root_thread_id,
        agent_slug=session.agent_id,
        uid=session.uid,
        app_id=session.app_id,
        turn_id=turn.id,
        session_record_id=session.id,
        input_payload={},
        status=run_status or status,
        run_type="chat",
    )
    db.add(run)
    await db.flush()
    return turn, run


async def _add_targets(db, count):
    """并发和分页用例的每条任务预约各有独立的真实目标。"""
    db.add_all(
        AgentInput(id=f"target-{index}", uid=SCOPE.uid, thread_id="target-thread", agent_slug="main", kind="follow_up", messages=[])
        for index in range(count)
    )
    await db.flush()


def _wakeup(wakeup_id, thread_id, *, due_at, target_input_id=None, **state):
    """构造任务或 GitHub 条件预约，保留实际提交状态。"""
    return SessionWakeup(
        id=wakeup_id,
        thread_id=thread_id,
        uid=SCOPE.uid,
        kind="input_terminal" if target_input_id else "github_watch",
        target_input_id=target_input_id,
        due_at=due_at,
        reason="检查",
        instruction="继续",
        idempotency_key=wakeup_id,
        intent_hash=wakeup_id,
        **state,
    )


async def test_delegation_parent_recovery_preserves_pending_child_attention(delegation_runtime):
    """父轮暂时恢复时，仍有效的子等待应保留原回报及待处理 Input。"""
    from yuxi.modules.agents.services.run_creation import create_resume_run

    factory, _ = delegation_runtime
    saved = await _submit_delegation(delegation_runtime)
    deadline = (utc_now() + timedelta(minutes=5)).isoformat()

    async with factory.begin() as db:
        root_session = await SessionRepository(db).get_session_by_thread_id("target-thread")
        root, previous = await _execution(db, root_session, "recovering-root", "waiting", run_status="interrupted")
        previous.input_payload = {"context_snapshot": {"model": "test:chat", "tool_approval_mode": "default"}}
        root.current_run_id = previous.id
        delegated = await db.get(AgentInput, saved["input_id"])
        delegated.status, delegated.turn_id = "consumed", root.id
        delegated.consumed_run_id, delegated.consumed_at = previous.id, utc_now()

        child_session = await SessionRepository(db).add_session(
            uid=SCOPE.uid, agent_id="main", project_id=root_session.project_id, thread_id="human-child"
        )
        child_session.parent_thread_id = root_session.thread_id
        child_session.tree_root_thread_id = root_session.thread_id
        child, child_run = await _execution(db, child_session, "human-child", "waiting", run_status="interrupted")
        child.current_run_id = child_run.id
        child.waitpoint = {"id": "child-question", "kind": "answer", "run_id": child_run.id}
        root.waitpoint = {
            "id": "first-cooperation",
            "kind": "cooperation",
            "run_id": previous.id,
            "waits": [{"target_turn_id": child.id, "deadline": deadline, "interrupt_id": "cooperation-tool"}],
        }

    query = select(SessionWakeup).where(SessionWakeup.kind == "delegation_attention")
    await service.scan_session_wakeups()
    async with factory.begin() as db:
        attention = (await db.scalars(query)).one()
        original_ids = attention.id, attention.input_id
        assert attention.observation["target_turn_id"] == child.id
        assert attention.observation["waitpoint_id"] == "child-question"
        assert (await db.get(AgentInput, attention.input_id)).status == "pending"

        parent = await db.get(AgentTurn, root.id)
        root_session = await SessionRepository(db).get_session_by_thread_id("target-thread")
        persisted_previous = await db.get(AgentRun, previous.id)
        resumed = await create_resume_run(
            db=db,
            agent_session=root_session,
            turn=parent,
            previous=persisted_previous,
            api_key_id=None,
            response={"cooperation-tool": {"reason": "session_message"}},
            metadata={},
        )
        resumed_id = resumed.id

    await service.scan_session_wakeups()
    async with factory.begin() as db:
        parent = await db.get(AgentTurn, root.id)
        assert parent.status == "running"
        attention = (await db.scalars(query)).one()
        preserved = attention.id, attention.input_id, attention.status, (await db.get(AgentInput, attention.input_id)).status
        running = await db.get(AgentRun, resumed_id)
        running.status, parent.status = "interrupted", "waiting"
        parent.waitpoint = {
            "id": "second-cooperation",
            "kind": "cooperation",
            "run_id": resumed_id,
            "waits": [{"target_turn_id": child.id, "deadline": deadline, "interrupt_id": "cooperation-tool-new"}],
        }

    await service.scan_session_wakeups()
    async with factory() as db:
        current_child = await db.get(AgentTurn, child.id)
        assert (current_child.status, current_child.waitpoint["id"]) == ("waiting", "child-question")
        attention = (await db.scalars(query)).one()
        assert (attention.id, attention.input_id, attention.status) == (*original_ids, "submitted")
        assert (await db.get(AgentInput, attention.input_id)).status == "pending"
        assert preserved == (*original_ids, "submitted", "pending")
