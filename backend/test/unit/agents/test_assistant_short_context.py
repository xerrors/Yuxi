"""使用真实图入口与 reducer 验证助理的 Turn 消息边界。"""

from contextlib import aclosing, nullcontext
from types import SimpleNamespace
from typing import NotRequired
from unittest.mock import AsyncMock

import pytest
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, interrupt
from pydantic import Field

from test.support.agent_stream_fixtures import FinalAnswerModel
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.runtime.base import GraphExecutionResult
from yuxi.modules.agents.runtime.middlewares.plugins import PluginsState
from yuxi.modules.agents.runtime.middlewares.skills import SkillsMiddleware
from yuxi.modules.agents.runtime.middlewares.steer import SteerMiddleware
from yuxi.modules.agents.runtime.middlewares.summary import YuxiSummarizationMiddleware
from yuxi.modules.agents.runtime.middlewares.tool_error_guard import ToolErrorGuardMiddleware
from yuxi.modules.agents.runtime.state import BaseState
from yuxi.modules.agents.services import runs
from yuxi.modules.agents.services.runner import RunContext, _consume_stream_with_cancel
from yuxi.modules.assistant.runtime import middleware as assistant_middleware
from yuxi.modules.assistant.runtime.graph import Assistant, AssistantContext
from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _UsageState(BaseState, PluginsState):
    """保留真实 Thread 产物 reducer，并观察不由助理拥有的用量字段。"""

    token_usage: NotRequired[dict]


class _RecordingModel(FinalAnswerModel):
    """保存模型实际接收的消息。"""

    requests: list[list] = Field(default_factory=list)
    replies: list[AIMessage] = Field(default_factory=list)
    tool_names: list[set[str]] = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        """实际工具节点仍由图装配，模型返回固定协议消息。"""
        self.tool_names.append({registered.name for registered in tools})
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        """以模型边界捕获上下文，避免用实现的筛选函数构造期望。"""
        self.requests.append(list(messages))
        reply = self.replies.pop(0) if self.replies else AIMessage(content="CURRENT_RESULT")
        return ChatResult(generations=[ChatGeneration(message=reply)])


def _runtime(monkeypatch, *, history=(), replies=(), tools=()):
    """只替换工作区与数据库 IO，图、摘要和技能 reducer 使用真实实现。"""
    context = AssistantContext(uid="short-context-user", thread_id="short-context-thread", run_id="run-1")
    monkeypatch.setattr(assistant_middleware, "load_assistant_workspace_prompt", lambda *args, **kwargs: "SHORT_WORKSPACE")
    monkeypatch.setattr(runs, "should_yield_for_steer", AsyncMock(return_value=False))
    load_history = AsyncMock(return_value=list(history))

    monkeypatch.setattr(assistant_middleware.pg_manager, "get_async_session_context", nullcontext)
    monkeypatch.setattr(
        assistant_middleware,
        "ThreadHistoryService",
        lambda db: SimpleNamespace(load_assistant_recent_dialogue=load_history),
    )
    model = _RecordingModel(replies=list(replies))

    graph = create_agent(
        model=model,
        tools=list(tools),
        middleware=[
            ToolErrorGuardMiddleware(),
            SteerMiddleware(),
            SkillsMiddleware(),
            AssistantMiddleware(context),
            YuxiSummarizationMiddleware(model=model, backend=None, trigger=("tokens", 1000000)),
            PatchToolCallsMiddleware(),
        ],
        state_schema=_UsageState,
        context_schema=AssistantContext,
        checkpointer=InMemorySaver(),
    )

    async def get_graph(self, **kwargs):
        """替代资源构图，保留 Assistant 与 BaseAgent 的原始执行入口。"""
        return graph

    monkeypatch.setattr(Assistant, "get_graph", get_graph)
    return Assistant(), context, graph, model, load_history


async def _run(agent, context, messages, *, turn_id):
    """消费实际协议流，并返回已经提交的图状态。"""
    final = None
    metadata = {"turn_id": turn_id, "run_id": context.run_id}
    stream_method = agent.stream_resume_with_state if isinstance(messages, Command) else agent.stream_messages_with_state
    source = stream_method(messages, context=context, metadata=metadata)
    async with aclosing(_consume_stream_with_cancel(source, RunContext(context.run_id, "owner"))) as stream:
        async for event in stream:
            if isinstance(event, GraphExecutionResult):
                final = event.checkpoint
    assert context.input_messages is None
    assert final is not None
    assert final.metadata["yuxi_run_id"] == context.run_id and final.metadata["turn_id"] == turn_id
    assert "run_id" not in final.metadata
    assert metadata == {"turn_id": turn_id, "run_id": context.run_id}
    return final


def _call(name, identity, args=None):
    return {"name": name, "id": identity, "args": args or {}}


@pytest.mark.parametrize("delivery", ["alongside", "after", "draft"])
async def test_authorized_lookup_runs_once_and_only_explicit_replies_are_sent(monkeypatch, delivery):
    """查询不等首回。允许同批发送、查完再发或只留草稿，均不能重做业务。"""
    effects = []

    @tool
    async def check_report() -> str:
        """查询本人报告。"""
        effects.append("checked")
        return "报告已收到"

    ask = _call("check_report", "query")
    answer = _call("send", "reply", {"content": "回报报告"})
    batches = {"alongside": [[ask, answer]], "after": [[ask], [answer]], "draft": [[ask]]}[delivery]
    replies = [AIMessage(content="", tool_calls=calls) for calls in batches] + [AIMessage("内部草稿")]
    history = [HumanMessage("请查一下。"), AIMessage("这里只有 send，查不了报告。")]
    agent, context, _, model, _ = _runtime(monkeypatch, history=history, replies=replies, tools=[check_report])
    message = build_chat_input_message("再查一次").with_metadata({"input_source": {"source": "assistant_channel", "channel": "feishu"}})
    context.prepare_input([message])
    saved = await _run(agent, context, [message.require_langchain_message()], turn_id="retry-query")
    assert effects == ["checked"] and len(model.requests) == len(batches) + 1
    assert {"check_report", "list_users", "send_to_assistant", "send", "list_agents"} <= model.tool_names[0]
    assert saved.values["messages"][-1].content == "内部草稿"
    results = [item for item in saved.values["messages"] if isinstance(item, ToolMessage)]
    assert all(item.status == "success" for item in results)
    assert [item.tool_call_id for item in results] == (["query"] if delivery == "draft" else ["query", "reply"])


async def test_steer_can_arrive_before_the_first_model_request(monkeypatch):
    agent, context, _, model, history = _runtime(monkeypatch)
    monkeypatch.setattr(runs, "should_yield_for_steer", AsyncMock(side_effect=lambda run_id: run_id == "run-1"))
    await _run(agent, context, [HumanMessage("原任务")], turn_id="same-turn")
    assert context.steer_before_model and not model.requests
    context.run_id = "run-2"
    await _run(agent, context, [HumanMessage("补充要求")], turn_id="same-turn")
    assert [m.text for m in model.requests[0] if isinstance(m, HumanMessage)] == ["原任务", "补充要求"]
    assert "list_users" in model.tool_names[0]
    history.assert_awaited_once()


async def test_focus_preserves_ordered_user_messages_without_background_envelopes():
    context = AssistantContext()
    messages = [
        build_chat_input_message(text).with_metadata({"input_source": {"source": source}})
        for source, text in [
            ("public_api", "继续 task:release"),
            ("assistant_wakeup", "后台唤醒上下文"),
            ("assistant_inbox", "外部通知"),
            ("scheduled_agent", "定时提醒"),
            ("assistant_channel", "截止日期沿用上次"),
        ]
    ]
    context.prepare_input(messages)
    assert context.focus == "继续 task:release\n截止日期沿用上次"


async def test_resume_finishes_waiting_tool_once_and_appends_user_input(monkeypatch):
    effects = []

    @tool
    async def legacy_wait() -> str:
        """模拟旧 checkpoint 中未完成的工具。"""
        interrupt("等待补充")
        effects.append("已恢复")
        return "resumed"

    replies = [
        AIMessage(content="", tool_calls=[_call("legacy_wait", "old-tool")]),
        AIMessage(content="", tool_calls=[_call("send", "resumed-ack", {"content": "收到补充"})]),
    ]
    agent, context, _, model, _ = _runtime(monkeypatch, replies=replies, tools=[legacy_wait])
    before = await _run(agent, context, [HumanMessage("后台开始")], turn_id="resume-turn")
    assert any(task.interrupts for task in before.tasks)

    context.run_id = "resume-run"
    message = build_chat_input_message("用户在恢复时追加").with_metadata({"input_source": {"source": "public_api"}})
    context.prepare_input([message])
    command = Command(resume="补充", update={"resume_user_input": (context.run_id, [message.require_langchain_message()])})
    saved = await _run(agent, context, command, turn_id="resume-turn")

    assert effects == ["已恢复"]
    assert {"legacy_wait", "send", "list_users"} <= model.tool_names[1]
    assert [m.tool_call_id for m in saved.values["messages"] if isinstance(m, ToolMessage)] == ["old-tool", "resumed-ack"]
    assert any(isinstance(item, HumanMessage) and item.content == message.content for item in model.requests[1])


async def test_new_turn_replaces_entire_batch_and_clears_only_message_scoped_state(monkeypatch):
    """批内多消息完整进入模型，旧摘要、悬空工具和技能退出，产物及用量保持。"""
    history = [HumanMessage("RECENT_USER"), AIMessage("RECENT_VISIBLE")]
    agent, context, graph, model, load_history = _runtime(monkeypatch, history=history)
    config = {"configurable": {"thread_id": context.thread_id}}
    usage = {"thread": {"total_tokens": 123}, "current_run_id": "old-run"}
    await graph.aupdate_state(
        config,
        {
            "messages": [
                HumanMessage("OLD_USER"),
                AIMessage(content="", tool_calls=[_call("send", "old-pending", {"content": "OLD"})]),
            ],
            "assistant_active_turn_id": "old-turn",
            "_summarization_event": {"summary_message": HumanMessage("OLD_SUMMARY"), "cutoff_index": 1},
            "_summarization_session_id": "old-summary-session",
            "activated_plugins": ["old-skill"],
            "artifacts": ["/home/user/workspace/outputs/old.txt"],
            "token_usage": usage,
        },
        as_node="model",
    )
    batch = [HumanMessage("BATCH_FIRST"), HumanMessage(content=[{"type": "text", "text": "BATCH_SECOND"}])]

    saved = await _run(agent, context, batch, turn_id="new-turn")

    assert [message.content for message in model.requests[-1] if isinstance(message, HumanMessage)] == [
        "RECENT_USER",
        batch[0].content,
        batch[1].content,
    ]
    assert [message.content for message in saved.values["messages"]] == [
        "RECENT_USER",
        "RECENT_VISIBLE",
        batch[0].content,
        batch[1].content,
        "CURRENT_RESULT",
    ]
    assert saved.values["assistant_active_turn_id"] == "new-turn"
    assert saved.values["_summarization_event"] is None and saved.values["_summarization_session_id"] is None
    assert saved.values["activated_plugins"] == []
    assert saved.values["artifacts"] == ["/home/user/workspace/outputs/old.txt"]
    assert saved.values["token_usage"] == usage
    load_history.assert_awaited_once_with(uid=context.uid, thread_id=context.thread_id, exclude_turn_id="new-turn")


async def test_missing_trusted_turn_or_batch_fails_before_model(monkeypatch):
    """缺失服务端身份或绕过助理输入入口时显式失败，不能猜测最后 Human。"""
    agent, context, graph, model, load_history = _runtime(monkeypatch)
    config = {"configurable": {"thread_id": context.thread_id}}
    with pytest.raises(ValueError, match="可信 turn_id"):
        async for _ in agent.stream_messages_with_state([HumanMessage("NO_TURN")], context=context):
            pass
    assert context.input_messages is None
    await graph.aupdate_state(config, {"assistant_active_turn_id": "old-turn"}, as_node="model")
    with pytest.raises(ValueError, match="缺少本批输入"):
        await graph.ainvoke({"messages": [HumanMessage("NEW_TURN")]}, {**config, "metadata": {"turn_id": "new-turn"}}, context=context)
    assert model.requests == []
    load_history.assert_not_awaited()
    assert context.input_messages is None
