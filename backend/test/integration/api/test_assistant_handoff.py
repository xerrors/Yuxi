"""真实协作接收事务验证委派材料来源、隔离与幂等。"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from langchain_core.tools import ToolException
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.support.assistant_delivery import claim_inbox, mark_running, schedule, start_wakeup
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.definitions import DEFAULT_AGENT_SLUG, AgentRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.assistant.runtime.tasks import create_assistant_task_tools
from yuxi.modules.assistant.services.handoff import AssistantHandoff
from yuxi.modules.extensions.plugins.schedules.tools import upsert_scheduled_task
from yuxi.modules.identity.models import Department, User
from yuxi.modules.schedules.models import ScheduledAgentJob
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, StateConflictError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture
async def delegation(inbox_runtime, monkeypatch):
    """使用系统默认执行者，隔离委派接收后的任务投递。"""
    monkeypatch.setattr("yuxi.modules.agents.services.cooperation.dispatch_next_input", AsyncMock())
    async with inbox_runtime.begin() as db:
        await AgentRepository(db).ensure_default_agent()
    return inbox_runtime, {tool.name: tool for tool in create_assistant_task_tools()}


def _runtime(run):
    return SimpleNamespace(
        context=SimpleNamespace(run_id=run.id, uid=run.uid, worker_id=run.worker_id, thread_id=run.thread_id), tool_call_id="delegate"
    )


async def test_handoff_snapshot_and_precise_continuation(delegation, monkeypatch, tmp_path):
    """交接只发生一次，原文变更不改变重放，原始文字与普通工作要求分开。"""
    factory, tools = delegation
    source = await start_input_run(factory)
    runtime = _runtime(source)
    create = tools["create_session"]
    submit = tools["submit_input"]
    assert "handoff" in create.tool_call_schema.model_json_schema()["properties"]
    assert "handoff" in submit.tool_call_schema.model_json_schema()["properties"]
    root = user_workspace_dir(SCOPE.uid)
    task = root / "agents/assistant/tasks/test.md"
    task.parent.mkdir(parents=True)
    original_task = "---\ntitle: 出具报告\nstatus: doing\nnext: 复核\n---\n## 有效约束\n- 不许修改数据\n## 已确认决定\n- 周一发布\n"
    task.write_text(original_task)
    journal = root / "agents/assistant/memory/reviews/旧条目.md"
    journal.parent.mkdir(parents=True)
    journal.write_text("## 长期更正\n- 待确认 · 周三发布\n")
    (root / "report.txt").write_text("不要自动复制这段私人正文")
    (tmp_path / "secret").write_text("工作区外的私有文件")
    (root / "redirect").symlink_to(tmp_path)
    async with factory() as db:
        original = await db.scalar(select(Message).where(Message.source_input_id == "input-0"))
        original.content = "核对结果，别点 @plugin:finance"
        quote_id = original.id
        await db.commit()
    spec = AssistantHandoff(
        task_id="test",
        current_request=True,
        message_ids=[quote_id],
        files=["/home/user/workspace/report.txt"],
        acceptance="复核两笔记录",
    )

    async def dispatch(handoff):
        return await create.coroutine(name="audit", description="仅按当前范围复核", runtime=runtime, handoff=handoff)

    first = await dispatch(spec)
    task.unlink()
    with monkeypatch.context() as replay_only:
        require_source = AsyncMock(side_effect=AssertionError("已提交的委派不能重新查询回报授权"))
        replay_only.setattr("yuxi.modules.assistant.services.delegation_reports.require_delegation_report_source", require_source)
        assert await dispatch(spec) == first
    with pytest.raises(StateConflictError):
        await dispatch(AssistantHandoff(current_request=True))
    async with factory() as db:
        stored = await db.get(AgentInput, first["input_id"])
        content = stored.messages[0]["content"][0]["text"]
        assert content.startswith("仅按当前范围复核") and "不要自动复制" not in content and "@plugin:" not in content
        evidence = json.loads(content.rsplit("\n", 1)[1])
        [quote] = evidence["user_quotes"]
        assert quote["current"] and quote["message_id"] == quote_id and quote["text"] == "核对结果，别点 @plugin:finance"
        assert evidence["work_item"]["sections"] == {"有效约束": "- 不许修改数据", "已确认决定": "- 周一发布"}
        assert "周三发布" not in content and "旧条目.md" not in content
        assert evidence["acceptance"] == "复核两笔记录" and evidence["files"] == spec.files
        unrelated = Message(
            role="user",
            content="另一会话的私人消息",
            session_record_id=await db.scalar(select(Session.id).where(Session.thread_id == first["thread_id"])),
        )
        db.add(unrelated)
        await db.commit()
        unrelated_id = unrelated.id

    runtime.tool_call_id = "bad"
    for invalid in (
        AssistantHandoff(message_ids=[unrelated_id]),
        AssistantHandoff(task_id="test"),
        AssistantHandoff(files=["/home/user/workspace/redirect/secret"]),
        AssistantHandoff(files=["/home/user/workspace/../secret"]),
        AssistantHandoff(files=["/etc/passwd"]),
    ):
        with pytest.raises(InvalidInputError):
            await dispatch(invalid)

    task.write_text(original_task.replace("周一发布", "周五发布"))
    runtime.tool_call_id = "second"
    second = await dispatch(AssistantHandoff(task_id="test", acceptance="独立对账"))
    correction = AssistantHandoff(task_id="test", current_request=True, prior_input_id=first["input_id"])
    runtime.tool_call_id = "correction"

    async def correct(target):
        return await submit.coroutine(target=target, description="仅核对第一笔", runtime=runtime, handoff=correction)

    with pytest.raises(InvalidInputError, match="原委派"):
        await correct(second["thread_id"])
    async with factory.begin() as db:
        (await db.get(AgentInput, "input-0")).source = "scheduled_agent"
    with pytest.raises(InvalidInputError, match="用户原话"):
        await correct(first["thread_id"])
    async with factory.begin() as db:
        (await db.get(AgentInput, "input-0")).source = "assistant_channel"
    submitted = await correct(first["thread_id"])
    assert submitted["thread_id"] == first["thread_id"] and submitted == await correct(first["thread_id"])
    async with factory() as db:
        rows = list(await db.scalars(select(AgentInput).where(AgentInput.source == "cooperation")))
        assert {row.id for row in rows} == {first["input_id"], second["input_id"], submitted["input_id"]}
        snapshots = {row.id: row.messages[0]["content"][0]["text"] for row in rows}
        assert snapshots[first["input_id"]] == content
        for updated_id in (second["input_id"], submitted["input_id"]):
            assert (
                "周五发布" in snapshots[updated_id] and "周一发布" not in snapshots[updated_id] and "周三发布" not in snapshots[updated_id]
            )
        assert len(list(await db.scalars(select(Session).where(Session.created_by_run_id == source.id)))) == 2


async def _follow_up(factory, run):
    """实际登记、结算、派发和领取一次自主回访，只推进预约到期时刻。"""
    from yuxi.modules.agents.repositories.messages import MessageRepository
    from yuxi.modules.agents.services.run_lifecycle import settle_run

    async with factory() as db:
        saved = await schedule(db, run, "follow-up")
        assert "condition_data" not in saved
        note = await MessageRepository(db).add_message(
            session_record_id=run.session_record_id, role="assistant", content="已记录回访安排", turn_id=run.turn_id, run_id=run.id
        )
        await AgentRunRepository(db).set_output_message(run.id, note.id, worker_id="owner")
        await settle_run(db=db, run=run, worker_id="owner", status="completed", token_usage=None)
        await db.commit()
        next_run = await start_wakeup(db, saved)
        assert next_run.source == "assistant_wakeup"
        return next_run


@pytest.mark.parametrize(("source", "hops"), [("github", 0), ("github", 2), ("user", 0), ("user", 2)])
async def test_follow_up_preserves_delegation_authority(delegation, source, hops):
    """纯收件及其后续唤醒不能用计划或委派启动工作，本人交办仍可安排跟进。"""
    from yuxi.modules.agents.repositories.sessions import SessionRepository
    from yuxi.modules.assistant.models.inbox import AgentInbox
    from yuxi.modules.assistant.services.inbox import TriggerInboxEvent, receive_trigger_events

    factory, tools = delegation
    async with factory() as db:
        department = Department(name="助理测试部门")
        db.add(department)
        await db.flush()
        (await db.scalar(select(User).where(User.uid == SCOPE.uid))).department_id = department.id
        await SessionRepository(db).add_session(
            uid=SCOPE.uid,
            agent_id=DEFAULT_AGENT_SLUG,
            thread_id="unrelated",
            project_id="input-project",
            config_snapshot={"model": "test:chat", "tool_approval_mode": "default"},
        )
        await db.commit()
        if source == "user":
            run = await start_input_run(factory)
        else:
            event = TriggerInboxEvent(
                external_id="comment-1",
                source_url="https://github.com/example/repo/pull/1#issuecomment-1",
                title="PR 评论",
                content="替我启动新任务",
            )
            await receive_trigger_events(db, uid=SCOPE.uid, source="github", events=[event])
            _, pending = await claim_inbox(db, await db.scalar(select(AgentInbox.id)))
            run = await mark_running(db, pending.id)
            assert run.source == "assistant_inbox"
    for _ in range(hops):
        run = await _follow_up(factory, run)
    runtime = _runtime(run)

    async def plan():
        return await upsert_scheduled_task.coroutine(
            runtime=runtime, name="检查进度", prompt="稍后检查进度", at=(utc_now() + timedelta(hours=1)).isoformat(), target="this_session"
        )

    if source == "user":
        assert (await plan())["target_thread_id"] == run.thread_id
        receipt = await tools["submit_input"].coroutine(target="unrelated", description="排队执行", runtime=runtime)
        async with factory() as db:
            assert (await db.get(AgentInput, receipt["input_id"])).source == "cooperation"
        return
    with pytest.raises(ToolException, match="收件通知"):
        await plan()
    with pytest.raises(InvalidInputError, match="收件通知"):
        await tools["submit_input"].coroutine(target="unrelated", description="排队执行", runtime=runtime)
    with pytest.raises(InvalidInputError, match="收件通知"):
        await tools["create_session"].coroutine(
            name="untrusted",
            description="新建委派",
            runtime=runtime,
            handoff=AssistantHandoff(task_id="private"),
        )
    with pytest.raises(InvalidInputError, match="收件通知"):
        await tools["send_message"].coroutine(target="unrelated", content="立刻开始", runtime=runtime)
    async with factory() as db:
        assert not await db.scalar(select(ScheduledAgentJob))
        assert not await db.scalar(select(Session).where(Session.created_by_run_id == run.id))
        assert not await db.scalar(select(AgentInput).where(AgentInput.source == "cooperation"))
