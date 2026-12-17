"""摘要中间件在模型报告上下文超限时的请求和归档。"""

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from yuxi.modules.agents.runtime.middlewares.summary import YuxiSummarizationMiddleware
from yuxi.modules.agents.runtime.workspace_files import create_agent_file_backend
from yuxi.modules.workspace import filesystem


@pytest.mark.unit
@pytest.mark.asyncio
async def test_overflow_compacts_recent_tool_result_and_keeps_full_file(tmp_path, monkeypatch):
    """模型超限后，大于默认预览但小于配置上限的结果仍可完整回读。"""
    workdir = tmp_path / "project"
    workdir.mkdir()
    monkeypatch.setattr(filesystem, "user_workspace_dir", lambda uid: tmp_path)
    model = FakeListChatModel(responses=["Earlier discussion"], profile={"max_input_tokens": 128000, "max_output_tokens": 32768})
    middleware = YuxiSummarizationMiddleware(
        model=model,
        backend=create_agent_file_backend(uid="test", workdir_path="project"),
        trigger=("tokens", 100_000),
        keep=("messages", 2),
        tool_result_offload_token_limit=8000,
    )
    content = "abcd" * 4000
    messages = [
        HumanMessage(content="previous"),
        AIMessage(content="answer"),
        HumanMessage(content="read this"),
        AIMessage(content="", tool_calls=[{"id": "file", "name": "read_file", "args": {"file_path": "/home/user/workspace/a"}}]),
        ToolMessage(content=content, name="read_file", tool_call_id="file"),
    ]

    async def handler(request):
        """拒绝超出预算的请求，校验摘要后的模型视图。"""
        tail = request.messages[-1]
        if len(tail.content) > 4000:
            raise ContextOverflowError("request too large")
        assert request.messages[-2].tool_calls[0]["id"] == tail.tool_call_id == "file"
        assert "Full output path:" in tail.content
        return ModelResponse(result=[AIMessage(content="done")])

    request = ModelRequest(model=model, messages=messages, state={"messages": messages})
    response = await middleware.awrap_model_call(request, handler)
    assert response.command.update["_summarization_event"]["cutoff_index"] > 0
    outputs = workdir / "outputs/large_tool_results"
    assert [path.read_text() for path in outputs.rglob("*") if path.is_file()] == [content]


@pytest.mark.unit
async def test_overflow_does_not_replace_earlier_tool_result(tmp_path, monkeypatch):
    """模型超限后转存末尾工具结果时，旧预览指向的同名文件仍可回读。"""
    (tmp_path / "project").mkdir()
    monkeypatch.setattr(filesystem, "user_workspace_dir", lambda uid: tmp_path)
    backend = create_agent_file_backend(uid="test", workdir_path="project")
    previous = f"{backend.artifacts_root}/large_tool_results/wait-0"
    assert (await backend.awrite(previous, "earlier result")).error is None
    model = FakeListChatModel(responses=["summary"], profile={"max_input_tokens": 128000})
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=backend, trigger=("tokens", 100_000), keep=("messages", 2), tool_result_offload_token_limit=None
    )
    content = "new result " * 2500
    messages = [
        HumanMessage(content="previous"),
        AIMessage(content="answer"),
        HumanMessage(content="next"),
        AIMessage(content="", tool_calls=[{"id": "wait-0", "name": "wait", "args": {}}]),
        ToolMessage(content=content, name="wait", tool_call_id="wait-0"),
    ]

    async def handler(request):
        tail = request.messages[-1]
        if tail.content == content:
            raise ContextOverflowError("request too large")
        path = tail.content.splitlines()[0].split("at this path: ", 1)[1]
        saved = await backend.adownload_files([previous, path])
        assert [item.content for item in saved] == [b"earlier result", content.encode()]
        return ModelResponse(result=[AIMessage(content="done")])

    await middleware.awrap_model_call(ModelRequest(model=model, messages=messages, state={"messages": messages}), handler)


@pytest.mark.unit
async def test_summary_keeps_recent_messages_after_earlier_message_removed(tmp_path, monkeypatch):
    """旧消息被移除后，连续压缩仍保留最近一轮，并追加到同一份历史文件。"""
    (tmp_path / "project").mkdir()
    monkeypatch.setattr(filesystem, "user_workspace_dir", lambda uid: tmp_path)
    model = FakeListChatModel(responses=["first summary", "second summary"], profile={"max_input_tokens": 128000})
    middleware = YuxiSummarizationMiddleware(
        model=model,
        backend=create_agent_file_backend(uid="test", workdir_path="project"),
        trigger=("tokens", 100_000),
        keep=("messages", 2),
    )
    messages = [
        HumanMessage(id="1", content="first question"),
        AIMessage(id="2", content="first answer"),
        HumanMessage(id="3", content="second question"),
        AIMessage(id="4", content="second answer"),
    ]
    first, _ = await middleware.aforce_summarize({"messages": messages})
    recent = [HumanMessage(id="5", content="third question"), AIMessage(id="6", content="third answer")]
    messages = messages[1:] + recent
    second, _ = await middleware.aforce_summarize({**first, "messages": messages})

    async def handler(request):
        assert request.messages[1:] == recent
        return ModelResponse(result=[AIMessage(content="done")])

    await middleware.awrap_model_call(ModelRequest(model=model, messages=messages, state={**second, "messages": messages}), handler)
    [history] = (tmp_path / "project/outputs/conversation_history").rglob("*.md")
    archived = history.read_text()
    assert "first question" in archived and "second question" in archived


@pytest.mark.unit
@pytest.mark.parametrize("manual", [True, False])
async def test_summary_drops_only_old_claude_thinking(tmp_path, monkeypatch, manual):
    """压缩后的首次调用和后续调用都丢弃旧签名，保留新推理。"""
    (tmp_path / "project").mkdir()
    monkeypatch.setattr(filesystem, "user_workspace_dir", lambda uid: tmp_path)
    model = FakeListChatModel(responses=["summary"], profile={"max_input_tokens": 128000})
    middleware = YuxiSummarizationMiddleware(
        model=model,
        backend=create_agent_file_backend(uid="test", workdir_path="project"),
        trigger=("tokens", 1),
        keep=("messages", 2),
    )
    answer = AIMessage(
        id="4",
        response_metadata={"model_provider": "anthropic"},
        content=[{"type": "thinking", "thinking": "old", "signature": "old"}, {"type": "text", "text": "answer"}],
    )
    messages = [HumanMessage(id="1", content="question"), AIMessage(id="2", content="reply"), HumanMessage(id="3", content="next"), answer]
    state = {"messages": messages}

    async def handler(request):
        assert request.messages[-1].content == [answer.content[1]]
        return ModelResponse(result=[AIMessage(content="done")])

    if manual:
        update, _ = await middleware.aforce_summarize(state)
    else:
        response = await middleware.awrap_model_call(ModelRequest(model=model, messages=messages, state=state), handler)
        update = response.command.update
    new = answer.model_copy(update={"id": "5"})
    effective = middleware._apply_event_to_messages([*messages, new], update["_summarization_event"])
    assert effective[-2].content == [answer.content[1]]
    assert effective[-1] == new
