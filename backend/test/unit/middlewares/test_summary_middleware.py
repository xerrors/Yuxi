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
