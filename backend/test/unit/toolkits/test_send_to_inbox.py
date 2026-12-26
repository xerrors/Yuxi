"""验证收件工具通过真实工具节点接收运行上下文。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from pydantic import ValidationError

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.assistant.services import inbox
from yuxi.modules.extensions.tools.builtin.send_to_inbox import send_to_inbox


async def test_send_to_inbox_injects_runtime(monkeypatch):
    """模型只提交标题和正文，调用身份由工具节点注入。"""
    db = object()

    @asynccontextmanager
    async def session():
        yield db

    receive = AsyncMock(return_value={"status": "received"})
    monkeypatch.setattr(pg_manager, "get_async_session_context", session)
    monkeypatch.setattr(inbox, "receive_run_inbox_event", receive)
    graph = StateGraph(MessagesState, context_schema=SimpleNamespace)
    graph.add_node("tools", ToolNode([send_to_inbox]))
    graph.add_edge(START, "tools")
    context = SimpleNamespace(uid="owner", thread_id="thread", run_id="run", worker_id="worker")
    args = {"content": "你好", "title": "你好"}
    message = AIMessage(content="", tool_calls=[{"name": "send_to_inbox", "args": args, "id": "call"}])
    result = await graph.compile().ainvoke({"messages": [message]}, context=context)
    response = result["messages"][-1]
    assert response.status == "success", response.content
    receive.assert_awaited_once_with(db, **vars(context), call_id="call", **args)


@pytest.mark.parametrize("extra", [{"runtime": {"uid": "other"}}, {"uid": "other"}])
def test_inbox_rejects_model_supplied_identity(extra):
    """工具只公开标题和正文，拒绝模型附带的身份字段。"""
    assert set(send_to_inbox.tool_call_schema.model_json_schema()["properties"]) == {"title", "content"}
    with pytest.raises(ValidationError) as error:
        send_to_inbox.args_schema.model_validate({"title": "你好", "content": "你好", **extra})
    assert error.value.errors()[0]["type"] == "extra_forbidden"
