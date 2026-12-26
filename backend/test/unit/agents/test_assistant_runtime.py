"""Assistant的运行身份、工具与提示词边界。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from yuxi.modules.agents.runtime import graph as runtime_graph
from yuxi.modules.agents.runtime.agent_backends.chatbot.context import ChatBotContext
from yuxi.modules.agents.runtime.checkpoint_cleanup import CheckpointCleanupModel
from yuxi.modules.agents.runtime.context import filter_declared_config
from yuxi.modules.agents.runtime.middlewares import authorization, memory
from yuxi.modules.agents.runtime.middlewares import summary as summary_module
from yuxi.modules.assistant.runtime import graph as assistant_graph
from yuxi.modules.assistant.runtime.graph import (
    Assistant,
    AssistantContext,
)
from yuxi.modules.assistant.runtime.prompt import build_assistant_prompt
from yuxi.modules.workspace.paths import ensure_user_workspace


def test_runtime_identity_cannot_be_set_through_agent_configuration():
    """伪造配置不能把普通 Agent 变成Assistant或修改可信名字。"""
    supplied = {
        "context": {
            "assistant": True,
            "assistant_name": "伪造",
            "system_prompt": "偏好简洁",
        }
    }
    filtered = filter_declared_config(supplied, ChatBotContext)["context"]
    assert filtered == {"system_prompt": "偏好简洁"}
    context = ChatBotContext()
    context.update_config(supplied["context"])
    assert not hasattr(context, "assistant")
    assert not hasattr(context, "assistant_name")
    assert context.system_prompt == "偏好简洁"


def test_assistant_settings_keep_model_and_plugins_but_hide_fixed_fields():
    """管理员打开助理设置时，仍不能改知识库、压缩和执行上限。"""
    from yuxi.modules.assistant.services.profile import _ASSISTANT_SETTINGS_HIDDEN, _assistant_settings_items

    items = _assistant_settings_items(AssistantContext.get_configurable_items(user_role="admin"))
    assert {"model", "plugins", "skills", "mcps"} <= items.keys()
    assert not _ASSISTANT_SETTINGS_HIDDEN & items.keys()


def test_assistant_defaults_use_normal_configuration_fields():
    """页面默认能力不另设执行禁令，显式配置仍走普通字段和授权。"""
    context = AssistantContext()
    assert set(context.tools) == {"web_search", "web_fetch"}
    assert context.plugins == []  # 历史冻结快照未写入选择时，运行时不会追溯启用新插件。
    assert context.skills == context.preload_skills == context.mcps == []
    assert context.knowledges == "all"
    context.update_config({"tools": ["web_fetch"], "skills": ["plugin"], "tool_approval_mode": "always_trust", "uid": "forged"})
    assert context.tools == ["web_fetch"]
    assert context.skills == ["plugin"]
    context.update_config({"plugins": []})
    assert context.plugins == []
    assert context.tool_approval_mode == "always_trust"
    assert context.uid != "forged"
    context.update({"tool_approval_mode": "default"})
    assert context.tool_approval_mode == "always_trust"


async def test_assistant_resources_use_current_resource_authorization(monkeypatch):
    """运行资源仍与当前授权求交集，基础工具由助理后端装配。"""
    from yuxi.modules.agents.runtime import context as context_module

    monkeypatch.setattr(
        context_module, "resolve_agent_resource_options", AsyncMock(return_value={"tools": [{"key": "web_fetch"}], "plugins": []})
    )
    actual = await context_module.normalize_agent_context_config(
        {"tools": ["execute", "web_fetch"], "skills": []}, db=object(), user=object(), context_schema=AssistantContext
    )
    assert actual["tools"] == ["web_fetch"]
    assert actual["skills"] == actual["mcps"] == actual["plugins"] == []
    assert actual["knowledges"] == "all"
    assert "tools" not in AssistantContext.get_configurable_items()


def test_assistant_authorization_rejects_unregistered_tools():
    """删除第二套白名单后，伪造调用仍不能执行未装配的工具。"""
    context = AssistantContext(
        registered_builtin_tool_names={"web_search", "web_fetch"},
        mcp_tool_sources={},
        skill_runtime_snapshot={"effective_skills": [], "preloaded_skills": [], "runtime_skills": {}},
    )
    assert not authorization.tool_allowed(context, "execute", {"activated_plugins": ["forged"]}, {})


@pytest.mark.asyncio
async def test_assistant_graph_registers_only_supported_tools(monkeypatch, tmp_path):
    """实际构图复用标准命令与合作能力，本地工作板无需专用工具。"""
    from yuxi.modules.extensions.mcp import service as mcp_service
    from yuxi.modules.extensions.web import services as web_services

    context = AssistantContext(
        plugins=["scheduled-tasks"],
        assistant_name="小语",
        uid="assistant-test-user",
        run_id="assistant-test-run",
        thread_id="assistant-test-thread",
        model="test-provider:test-model",
        workdir_relative_path="agents/assistant",
        workdir_path="/home/user/workspace/agents/assistant",
        _runtime_prepared=True,
    )
    saver = InMemorySaver()
    monkeypatch.setattr(runtime_graph, "get_langgraph_checkpointer", lambda _: saver)
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "users"))
    ensure_user_workspace(context.uid)
    monkeypatch.setattr(runtime_graph, "load_chat_model", lambda **_: CheckpointCleanupModel())
    monkeypatch.setattr(summary_module, "load_chat_model", lambda **_: CheckpointCleanupModel())
    monkeypatch.setattr(memory, "load_memory_prompt", AsyncMock(return_value="既有偏好"))
    resolve_mcp = AsyncMock(return_value={})
    monkeypatch.setattr(mcp_service, "resolve_runtime_mcp_tools", resolve_mcp)
    monkeypatch.setattr(web_services, "available_web_tools", AsyncMock(return_value={"web_search", "web_fetch"}))
    monkeypatch.setattr(runtime_graph, "sync_agent_context_skills", AsyncMock())
    graph = await Assistant().get_graph(context=context)

    assert not any(node.startswith("HumanInTheLoopMiddleware.") for node in graph.nodes)
    tools = set(graph.nodes["tools"].bound.tools_by_name)
    assert {
        "send",
        "list_message_channels",
        "list_users",
        "send_to_assistant",
        "schedule_wakeup",
        "create_session",
        "list_scheduled_tasks",
        "read_thread_messages",
        "execute",
        "wait_command",
        "stop_command",
        "watch_github",
    } <= tools
    assert not {"list_workboard", "check_workboard", "ask_user_question", "remember_memory"} & tools
    create_tool = graph.nodes["tools"].bound.tools_by_name["create_session"]
    create_schema = create_tool.tool_call_schema.model_json_schema()["properties"]
    assert set(create_schema) == {"name", "description", "agent_id", "report_policy", "handoff", "report_channel"}
    assert create_schema["report_policy"]["enum"] == ["all", "exceptions", "silent"]
    assert create_schema["report_policy"]["default"] == "all"

    def unexpected(*args, **kwargs):
        """清理图不允许读取运行时外部资源。"""
        raise AssertionError("清理图读取了模型或沙盒")

    with monkeypatch.context() as cleanup_patch:
        for name in (
            "load_chat_model",
            "resolve_chat_model_spec",
            "sync_agent_context_skills",
            "create_memory_middleware",
            "resolve_configured_runtime_tools",
        ):
            cleanup_patch.setattr(runtime_graph, name, unexpected)
        cleanup_patch.setattr(runtime_graph, "create_agent_file_backend", unexpected)
        cleanup_patch.setattr(summary_module, "load_chat_model", unexpected)
        cleanup_patch.setattr(assistant_graph, "build_assistant_prompt", unexpected)
        cleanup = await Assistant().get_graph(context=context, checkpoint_only=True)
    assert set(graph.channels) <= set(cleanup.channels)
    assert set(cleanup.nodes) == set(graph.nodes)
    from langchain_core.messages import AIMessage

    from yuxi.modules.agents.runtime.checkpoint_cleanup import cancel_waitpoint_checkpoint

    config = {"configurable": {"thread_id": context.thread_id}}
    await graph.aupdate_state(
        config,
        {"messages": [AIMessage(id="pending", content="", tool_calls=[{"id": "write", "name": "write_file", "args": {}}])]},
        as_node="model",
    )
    await cancel_waitpoint_checkpoint(cleanup, config)
    saved = await graph.aget_state(config)
    assert not saved.next and not saved.interrupts
    assert saved.values["messages"][-1].tool_call_id == "write"
    assert saved.values["messages"][-1].content == "[已取消]"


def test_assistant_prompt_keeps_identity_and_personalization_below_fixed_rules(monkeypatch):
    """提供可预约的当前时间，名字和偏好仍不能取代固定约束。"""
    from datetime import datetime

    from yuxi.modules.assistant.runtime import prompt as prompt_module

    monkeypatch.setattr(prompt_module, "shanghai_now", lambda: datetime.fromisoformat("2026-10-31T14:23:45+08:00"))
    context = SimpleNamespace(
        assistant_name="小语",
        workdir_path="/home/user/workspace/agents/assistant",
        system_prompt="请用简短句子回答。",
    )
    prompt = build_assistant_prompt(context)
    assert "2026-10-31T14:23:45+08:00" in prompt
    assert "小语" in prompt
    assert context.workdir_path in prompt
    assert prompt.index("固定规则") < prompt.index(context.system_prompt)


async def test_send_returns_only_validated_communication_content():
    """发送工具只返回已校验的内容，渠道送达状态由发件队列记录。"""
    from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware

    context = SimpleNamespace(uid="tool-user", run_id="tool-run")
    tools = {tool.name: tool for tool in AssistantMiddleware(context).tools}
    assert set(tools) == {
        "send",
        "list_message_channels",
        "list_users",
        "send_to_assistant",
        "create_session",
        "submit_input",
        "send_message",
        "cancel_turn",
        "list_sessions",
        "list_agents",
        "get_result",
        "read_thread_messages",
        "search_thread_messages",
        "schedule_wakeup",
        "list_wakeups",
        "cancel_wakeup",
        "watch_github",
    }
    assert await tools["send"].ainvoke({"content": "给用户的内容"}) == {"content": "给用户的内容"}
    with pytest.raises(ValueError, match="不能为空"):
        await tools["send"].ainvoke({"content": "   "})


@pytest.mark.asyncio
async def test_assistant_schedule_details_require_registered_identity(monkeypatch):
    """定时任务摘要只对当前用户登记的助理固定授权。"""
    from yuxi.modules.assistant.repositories import bindings

    identity = AsyncMock(return_value=("assistant-agent", "小语"))
    monkeypatch.setattr(bindings, "assistant_identity", identity)
    backend = Assistant()
    agent = SimpleNamespace(slug="assistant-agent")
    job = SimpleNamespace(id="schedule-1")

    assert await backend.schedule_job_details(db=object(), user=object(), agent_item=agent, job=job) == {
        "is_assistant": True,
        "agent_name": "小语",
        "tool_approval_mode": "always_trust",
    }
    agent.slug = "other-agent"
    assert await backend.schedule_job_details(db=object(), user=object(), agent_item=agent, job=job) == {}
    assert identity.await_count == 2


@pytest.mark.parametrize("uid,run_id", [(None, None), ("tool-user", None), (None, "tool-run")])
def test_assistant_without_run_identity_omits_send(uid, run_id):
    """无运行身份时不装配发送工具，工作区上下文钩子仍可用于构图。"""
    from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware

    middleware = AssistantMiddleware(SimpleNamespace(uid=uid, run_id=run_id))
    assert [tool.name for tool in middleware.tools] == []
