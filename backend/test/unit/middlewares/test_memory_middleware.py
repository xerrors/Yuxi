from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from yuxi.modules.agents.runtime.middlewares import memory as memory_middleware

pytestmark = pytest.mark.unit


async def test_disabled_memory_skips_injection_even_with_cooperation(monkeypatch: pytest.MonkeyPatch):
    async def fake_load(_uid: str):
        return None

    monkeypatch.setattr(memory_middleware, "load_memory_prompt", fake_load)

    middleware = await memory_middleware.create_memory_middleware(SimpleNamespace(uid="user-1", plugins=["session-cooperation"]))

    assert middleware is None


@pytest.mark.parametrize("content", ["", "偏好中文"])
async def test_create_memory_middleware_registers_fixed_tool_schema(monkeypatch: pytest.MonkeyPatch, content: str):
    async def fake_load(_uid: str):
        return content

    monkeypatch.setattr(memory_middleware, "load_memory_prompt", fake_load)

    middleware = await memory_middleware.create_memory_middleware(SimpleNamespace(uid="user-1"))

    assert middleware is not None
    assert f"<memory_data>\n{content}\n</memory_data>" in middleware.system_prompt
    assert [tool.name for tool in middleware.tools] == ["remember_memory"]
    remember_schema = middleware.tools[0].tool_call_schema.model_json_schema()
    assert set(remember_schema["properties"]) == {"content", "replaces"}


async def test_oversized_memory_write_returns_error_tool_message():
    """记忆服务拒写时，工具状态和模型收到的错误正文必须一致。"""
    tools = ToolNode(memory_middleware.YuxiMemoryMiddleware("").tools, handle_tool_errors=False)
    graph = StateGraph(MessagesState).add_node("tools", tools).set_entry_point("tools").compile()
    context = SimpleNamespace(uid="user-1", thread_id="thread-1", run_id="run-1", worker_id="worker-1")
    call = {"name": "remember_memory", "id": "call-1", "args": {"content": "x" * 4097}}

    result = await graph.ainvoke({"messages": [AIMessage(content="", tool_calls=[call])]}, context=context)

    message = result["messages"][-1]
    assert message.tool_call_id == call["id"]
    assert json.loads(message.content) == {"status": "error", "error": "content 超过 4096 bytes"}
    assert message.status == "error"
