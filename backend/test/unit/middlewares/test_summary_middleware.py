from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deepagents.backends import CompositeBackend
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, get_buffer_string

from yuxi.modules.agents.runtime.middlewares.summary import YuxiSummarizationMiddleware, create_summary_middleware
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.modules.agents.runtime.sandbox.command_tools import create_command_tools
from yuxi.modules.agents.tool_results import SAVED_MEDIA_KEY
from yuxi.modules.workspace.runtime_paths import workdir_runtime_paths

WORKDIR_PATH = "/home/user/workspace/projects/11111111-1111-4111-8111-111111111111"
VIRTUAL_PATH_LARGE_TOOL_RESULTS, VIRTUAL_PATH_CONVERSATION_HISTORY = workdir_runtime_paths(WORKDIR_PATH)


class _DummyModel:
    _llm_type = "test-chat"
    profile = {"max_input_tokens": 128000, "max_output_tokens": 32768}

    def _get_ls_params(self) -> dict[str, str]:
        return {"ls_provider": "openai"}

    def with_retry(self, **_kwargs):
        return self

    def invoke(self, _prompt: str, config: dict | None = None) -> SimpleNamespace:
        return SimpleNamespace(text="summary")

    async def ainvoke(self, prompt: str, config: dict | None = None, **kwargs) -> SimpleNamespace:
        self.output_limit = kwargs.get("max_tokens")
        return self.invoke(prompt, config=config)


class _RecordingModel(_DummyModel):
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def invoke(self, prompt: str, config: dict | None = None) -> SimpleNamespace:
        self.prompts.append(prompt)
        return SimpleNamespace(text="summary")


class _FailingSummaryModel(_RecordingModel):
    def invoke(self, prompt: str, config: dict | None = None) -> SimpleNamespace:
        self.prompts.append(prompt)
        raise RuntimeError("summary failed")


class _EmptySummaryModel(_RecordingModel):
    def invoke(self, prompt: str, config: dict | None = None) -> SimpleNamespace:
        self.prompts.append(prompt)
        return SimpleNamespace(text="  ")


class _MemoryBackend:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str]] = []
        self.files: dict[str, str] = {}

    def download_files(self, paths: list[str]) -> list[SimpleNamespace]:
        responses = []
        for path in paths:
            if path in self.files:
                responses.append(SimpleNamespace(content=self.files[path].encode("utf-8"), error=None))
            else:
                responses.append(SimpleNamespace(content=None, error="file_not_found"))
        return responses

    def write(self, path: str, content: str) -> SimpleNamespace:
        self.writes.append((path, content))
        self.files[path] = content
        return SimpleNamespace(error=None)

    def edit(self, path: str, old_string: str, new_string: str) -> SimpleNamespace:
        self.writes.append((path, new_string))
        self.files[path] = new_string
        return SimpleNamespace(error=None)

    async def adownload_files(self, paths: list[str]) -> list[SimpleNamespace]:
        return self.download_files(paths)

    async def awrite(self, path: str, content: str) -> SimpleNamespace:
        return self.write(path, content)

    async def aedit(self, path: str, old_string: str, new_string: str) -> SimpleNamespace:
        return self.edit(path, old_string, new_string)


class _FailingWriteBackend(_MemoryBackend):
    def write(self, path: str, content: str) -> SimpleNamespace:
        return SimpleNamespace(error="disk full")


class _FailingHistoryWriteBackend(_MemoryBackend):
    def write(self, path: str, content: str) -> SimpleNamespace:
        if path.startswith(VIRTUAL_PATH_CONVERSATION_HISTORY):
            return SimpleNamespace(error="disk full")
        return super().write(path, content)


def _scoped_backend(memory: _MemoryBackend | None = None) -> CompositeBackend:
    """按 Yuxi 契约构造 outputs 根的 CompositeBackend，验证前缀自动派生。"""
    return CompositeBackend(
        default=memory if memory is not None else _MemoryBackend(),
        routes={},
        artifacts_root=f"{WORKDIR_PATH}/outputs",
    )


def _expected_tool_result_path(content: str, tool_name: str = "query_kb") -> str:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    return f"{VIRTUAL_PATH_LARGE_TOOL_RESULTS}/{tool_name}-{digest}.txt"


async def _compact_messages(messages: list, backend, token_limit: int | None = 300) -> list:
    middleware = YuxiSummarizationMiddleware(
        model=_DummyModel(),
        backend=backend,
        trigger=("tokens", 100_000),
        keep=("messages", 10),
        tool_result_offload_token_limit=token_limit,
        tool_arg_max_length=2000,
    )
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS
    return await middleware._compact_messages(messages)


def test_summary_rejects_unsupported_trigger():
    """摘要只接受生产配置使用的 token 触发条件。"""
    with pytest.raises(ValueError, match="token"):
        YuxiSummarizationMiddleware(model=_DummyModel(), backend=_MemoryBackend(), trigger=("messages", 3), keep=("messages", 1))


def _tool_messages() -> list:
    return [
        HumanMessage(content="请查询一下项目资料"),
        AIMessage(
            content="我先查资料",
            tool_calls=[
                {
                    "id": "call-1",
                    "name": "query_kb",
                    "args": {"query": "very sensitive query payload"},
                }
            ],
            additional_kwargs={
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "query_kb", "arguments": '{"query":"raw"}'},
                    }
                ],
                "function_call": {"name": "query_kb"},
            },
            response_metadata={"finish_reason": "tool_calls"},
        ),
        ToolMessage(content="TOOL_RESULT_SHOULD_NOT_BE_SUMMARIZED", tool_call_id="call-1", name="query_kb"),
        AIMessage(content="最终答案保留"),
    ]


def _model_request(messages: list) -> ModelRequest:
    return ModelRequest(
        model=_DummyModel(),
        messages=messages,
        system_message=None,
        tools=[],
        runtime=SimpleNamespace(context={}, config={}),
        state={"messages": messages},
    )


def _content_char_counter(messages, **_kwargs) -> int:
    total = 0
    for message in messages:
        if message is None:
            continue
        content = getattr(message, "content", "")
        if isinstance(content, list):
            total += sum(len(str(item)) for item in content)
        else:
            total += len(str(content))
    return total


@pytest.fixture
def compression_events(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """捕获 YuxiSummarizationMiddleware 通过 stream writer 推送的压缩事件。"""
    emitted: list[dict] = []
    monkeypatch.setattr(
        "yuxi.modules.agents.runtime.middlewares.summary.get_stream_writer",
        lambda: lambda payload: emitted.append(payload),
    )
    return emitted


@pytest.mark.unit
def test_create_summary_middleware_uses_deepagents_with_yuxi_outputs_root() -> None:
    memory = _MemoryBackend()
    middleware = create_summary_middleware(
        model=_DummyModel(),
        backend=_scoped_backend(memory),
        trigger=("tokens", 90_000),
        keep=("tokens", 45_000),
    )

    assert isinstance(middleware, SummarizationMiddleware)
    assert isinstance(middleware, YuxiSummarizationMiddleware)
    assert middleware._backend.default is memory
    assert middleware._history_path_prefix == VIRTUAL_PATH_CONVERSATION_HISTORY
    assert middleware._large_tool_results_prefix == VIRTUAL_PATH_LARGE_TOOL_RESULTS
    assert middleware._lc_helper.trigger == ("tokens", 90_000)
    assert middleware._lc_helper.keep == ("tokens", 45_000)
    assert middleware.tool_result_offload_token_limit == 300


@pytest.mark.unit
async def test_create_summary_middleware_passes_custom_summary_prompt() -> None:
    model = _RecordingModel()
    middleware = create_summary_middleware(
        model=model,
        backend=_scoped_backend(),
        trigger=("tokens", 1),
        keep=("messages", 1),
        summary_prompt="CUSTOM SUMMARY PROMPT\n用户要求和偏好必须记录\n{messages}",
    )

    assert await middleware._acreate_summary(_tool_messages()) == "summary"

    prompt = model.prompts[0]
    assert prompt.startswith("CUSTOM SUMMARY PROMPT")
    assert "用户要求和偏好必须记录" in prompt
    assert "最终答案保留" in prompt


@pytest.mark.unit
async def test_wrap_model_call_ignores_provider_reported_usage_for_token_trigger() -> None:
    backend = _MemoryBackend()
    model = _RecordingModel()
    messages = [
        HumanMessage(content="short user turn"),
        AIMessage(
            content="short answer",
            usage_metadata={"input_tokens": 200_000, "output_tokens": 100, "total_tokens": 200_100},
            response_metadata={"model_provider": "openai"},
        ),
        HumanMessage(content="next short turn"),
    ]
    middleware = create_summary_middleware(
        model=model,
        backend=_scoped_backend(backend),
        trigger=("tokens", 1_000),
        keep=("messages", 1),
    )
    captured_messages: list | None = None

    async def handler(request: ModelRequest) -> ModelResponse:
        nonlocal captured_messages
        captured_messages = request.messages
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert not isinstance(result, ExtendedModelResponse)
    assert captured_messages == messages
    assert model.prompts == []
    assert backend.writes == []


@pytest.mark.unit
async def test_compact_messages_only_replaces_tool_message_content() -> None:
    backend = _MemoryBackend()
    messages = _tool_messages()

    sanitized = await _compact_messages(messages, backend, token_limit=8)

    assert [message.type for message in sanitized] == ["human", "ai", "tool", "ai"]
    assert sanitized[0] is messages[0]
    assert sanitized[1] is messages[1]
    assert sanitized[3] is messages[3]
    assert sanitized[1].tool_calls == messages[1].tool_calls
    assert sanitized[1].additional_kwargs == messages[1].additional_kwargs
    assert sanitized[1].response_metadata == messages[1].response_metadata
    assert isinstance(sanitized[2], ToolMessage)
    assert sanitized[2] is not messages[2]
    assert sanitized[2].tool_call_id == messages[2].tool_call_id
    assert sanitized[2].content != messages[2].content

    assert backend.writes == [(_expected_tool_result_path(messages[2].content), messages[2].content)]
    formatted = get_buffer_string(sanitized)
    assert "Tool calls omitted from summary input" not in formatted
    assert "[Tool result saved]" in formatted
    assert "Tool: query_kb" in formatted
    assert "Tool call id" not in formatted
    assert f"Full output path: {_expected_tool_result_path(messages[2].content)}" in formatted
    assert "[HEAD]" in formatted
    assert "最终答案保留" in formatted


@pytest.mark.unit
@pytest.mark.parametrize(
    ("tool_result_offload_token_limit", "tool_content", "expect_preview"),
    [
        pytest.param(10, "BEGIN\n" + ("middle\n" * 2000) + "END", True, id="limits_preview"),
        pytest.param(0, "SECRET_RESULT_SHOULD_NOT_BE_IN_PROMPT", False, id="omits_preview"),
    ],
)
async def test_compact_messages_writes_large_tool_result_and_limits_preview(
    tool_result_offload_token_limit: int,
    tool_content: str,
    expect_preview: bool,
) -> None:
    backend = _MemoryBackend()
    messages = [
        HumanMessage(content="查资料"),
        AIMessage(content="", tool_calls=[{"id": "call-1", "name": "query_kb", "args": {}}]),
        ToolMessage(content=tool_content, tool_call_id="call-1", name="query_kb"),
    ]

    sanitized = await _compact_messages(messages, backend, token_limit=tool_result_offload_token_limit)
    formatted = get_buffer_string(sanitized)

    assert backend.writes == [(_expected_tool_result_path(tool_content), tool_content)]
    assert sanitized[1] is messages[1]
    assert isinstance(sanitized[2], ToolMessage)
    assert "[Tool result saved]" in formatted
    assert f"Full output path: {_expected_tool_result_path(tool_content)}" in formatted
    assert "Truncated" in formatted
    assert ("Output preview:" in formatted) is expect_preview
    if expect_preview:
        preview_text = str(sanitized[2].content).split("Output preview:\n", 1)[1].split("\n[Truncated", 1)[0]
        assert len(preview_text) <= tool_result_offload_token_limit * 4
        assert "BEGIN" in formatted
        assert "[HEAD]" in formatted
        assert "[MIDDLE]" in formatted
        assert "[TAIL]" in formatted
        assert "END" in formatted
        assert len(sanitized[2].content) < len(tool_content)
    else:
        assert tool_content not in formatted


@pytest.mark.unit
async def test_compact_messages_without_tool_result_limit_keeps_tool_results() -> None:
    """tool_result_offload_token_limit 为 None 表示关闭 offload，工具结果保持原样。"""
    backend = _MemoryBackend()
    tool_content = "SECRET_RESULT_SHOULD_NOT_BE_OFFLOADED\n" + ("middle\n" * 500)
    messages = [
        HumanMessage(content="查资料"),
        AIMessage(content="", tool_calls=[{"id": "call-1", "name": "query_kb", "args": {}}]),
        ToolMessage(content=tool_content, tool_call_id="call-1", name="query_kb"),
    ]

    sanitized = await _compact_messages(messages, backend, token_limit=None)

    assert backend.writes == []
    assert isinstance(sanitized[2], ToolMessage)
    assert sanitized[2] is messages[2]
    assert sanitized[2].content == tool_content


@pytest.mark.unit
async def test_compaction_does_not_replace_tool_result_when_recoverable_write_fails() -> None:
    backend = _FailingWriteBackend()
    content = "important result" * 100
    messages = [ToolMessage(content=content, tool_call_id="call-1", name="query_kb")]
    middleware = YuxiSummarizationMiddleware(
        model=_DummyModel(),
        backend=backend,
        trigger=("tokens", 1),
        keep=("messages", 1),
        token_counter=_content_char_counter,
        tool_result_offload_token_limit=1,
    )
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS

    with pytest.raises(RuntimeError, match="Failed to write tool result"):
        await middleware._compact_messages(messages)

    assert messages[0].content == content


@pytest.mark.unit
async def test_compaction_rejects_large_tool_result_without_recoverable_backend() -> None:
    content = "important result" * 100
    message = ToolMessage(content=content, tool_call_id="call-1", name="query_kb")

    with pytest.raises(RuntimeError, match="backend is unavailable"):
        await _compact_messages([message], None, token_limit=1)

    assert message.content == content


@pytest.mark.unit
@pytest.mark.parametrize("name", ["query_kb", "web_search", "other_tool"])
async def test_tool_result_preview_is_bounded_and_full_output_is_recoverable(name) -> None:
    backend = _MemoryBackend()
    content = json.dumps({"results": [{"content": "正文" * 1000}]}, ensure_ascii=False)
    message = ToolMessage(content=content, tool_call_id="call-1", name=name)

    [compacted] = await _compact_messages([message], backend, token_limit=24)

    preview = compacted.content.split("Output preview:\n", 1)[1].split("\n[Truncated", 1)[0]
    assert len(preview) <= 96
    assert backend.files[_expected_tool_result_path(content, name)] == content


@pytest.mark.unit
async def test_force_summary_returns_checkpoint_update_without_adding_messages() -> None:
    backend = _MemoryBackend()
    model = _RecordingModel()
    messages = [
        HumanMessage(content="第一问"),
        AIMessage(content="第一答"),
        HumanMessage(content="第二问"),
        AIMessage(content="第二答"),
        HumanMessage(content="继续"),
    ]
    middleware = YuxiSummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("tokens", 100_000),
        keep=("messages", 2),
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS

    update, result = await middleware.aforce_summarize({"messages": messages})

    assert result["status"] == "completed"
    assert result["compressed_messages"] == 3
    assert result["after_tokens"] < result["before_tokens"] + 200
    assert "messages" not in update
    assert update["_summarization_event"]["cutoff_index"] == 3
    assert update["_summarization_event"]["file_path"].startswith(VIRTUAL_PATH_CONVERSATION_HISTORY)
    assert len(model.prompts) == 1
    assert "第一问" in model.prompts[0]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_force_summary_reports_persisted_uncompacted_tail_tokens() -> None:
    backend = _MemoryBackend()
    large_result = "preserved tool result " * 300
    messages = [
        HumanMessage(content="第一问"),
        AIMessage(content="第一答"),
        HumanMessage(content="请读取工具结果"),
        AIMessage(content="", tool_calls=[{"id": "call-1", "name": "query_kb", "args": {}}]),
        ToolMessage(content=large_result, tool_call_id="call-1", name="query_kb"),
    ]
    middleware = YuxiSummarizationMiddleware(
        model=_RecordingModel(),
        backend=backend,
        trigger=("tokens", 100_000),
        keep=("messages", 2),
        token_counter=_content_char_counter,
        tool_result_offload_token_limit=1,
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS

    update, result = await middleware.aforce_summarize({"messages": messages})

    persisted_view = middleware._apply_event_to_messages(messages, update["_summarization_event"])
    assert result["after_tokens"] == _content_char_counter(persisted_view)
    assert result["after_tokens"] >= len(large_result)


@pytest.mark.unit
@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            {
                "trigger_tokens": 500,
                "tool_result_offload_token_limit": 1,
                "keep": 3,
                "extra_turns": 0,
                "expect_extended": False,
                "expect_summary_count": 0,
                "expect_offload_marker_in_captured": True,
                "expect_truncated_in_captured": True,
                "expect_full_content_in_summary": False,
                "expect_history_write": False,
            },
            id="compaction_only_without_state_mutation",
        ),
        pytest.param(
            {
                "trigger_tokens": 100,
                "tool_result_offload_token_limit": 1,
                "keep": 2,
                "extra_turns": 1,
                "expect_extended": True,
                "expect_summary_count": 1,
                "expect_offload_marker_in_captured": False,
                "expect_truncated_in_captured": False,
                "expect_full_content_in_summary": False,
                "expect_history_write": True,
            },
            id="summary_offloads_tool_results_outside_keep_window",
        ),
        pytest.param(
            {
                "trigger_tokens": 500,
                "tool_result_offload_token_limit": None,
                "keep": 2,
                "extra_turns": 0,
                "expect_extended": True,
                "expect_summary_count": 1,
                "expect_offload_marker_in_captured": False,
                "expect_truncated_in_captured": False,
                "expect_full_content_in_summary": True,
                "expect_history_write": True,
            },
            id="offload_disabled_sends_raw_result_to_summary_only",
        ),
    ],
)
async def test_wrap_model_call_offloads_large_tool_results(scenario: dict) -> None:
    """大工具结果先生成可恢复视图，仍超阈值时再生成摘要。"""
    backend = _MemoryBackend()
    model = _RecordingModel()
    large_result = "BEGIN\n" + ("raw result payload\n" * 200)
    if scenario["expect_full_content_in_summary"]:
        large_result += "END"
    messages = [
        HumanMessage(content="查资料"),
        AIMessage(content="", tool_calls=[{"id": "call-1", "name": "query_kb", "args": {}}]),
        ToolMessage(content=large_result, tool_call_id="call-1", name="query_kb"),
        AIMessage(content="资料已整理"),
        HumanMessage(content="继续"),
    ]
    for index in range(scenario["extra_turns"]):
        messages.extend([AIMessage(content=f"可以继续{index}"), HumanMessage(content=f"新问题{index}")])
    middleware = YuxiSummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("tokens", scenario["trigger_tokens"]),
        keep=("messages", scenario["keep"]),
        token_counter=_content_char_counter,
        tool_result_offload_token_limit=scenario["tool_result_offload_token_limit"],
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS
    captured_messages: list | None = None

    async def handler(request: ModelRequest) -> ModelResponse:
        nonlocal captured_messages
        captured_messages = request.messages
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert isinstance(result, ExtendedModelResponse) is scenario["expect_extended"]
    assert len(model.prompts) == scenario["expect_summary_count"]
    assert messages[2].content == large_result
    if scenario["tool_result_offload_token_limit"] is not None:
        # None 场景按新语义关闭 offload，不产生工具结果写入，由专项测试单独覆盖。
        assert (_expected_tool_result_path(large_result), large_result) in backend.writes
    history_writes = [write_path for write_path, _content in backend.writes if write_path.startswith(VIRTUAL_PATH_CONVERSATION_HISTORY)]
    assert bool(history_writes) is scenario["expect_history_write"]

    assert captured_messages is not None
    formatted = get_buffer_string(captured_messages)
    assert ("[Tool result saved]" in formatted) is scenario["expect_offload_marker_in_captured"]
    assert ("Truncated" in formatted) is scenario["expect_truncated_in_captured"]
    assert "raw result payload" not in formatted

    if scenario["expect_summary_count"]:
        assert ("[Tool result saved]" in model.prompts[0]) is (scenario["tool_result_offload_token_limit"] is not None)
        assert ("END" in model.prompts[0]) is scenario["expect_full_content_in_summary"]


@pytest.mark.unit
async def test_wrap_model_call_does_not_sanitize_without_summary_trigger() -> None:
    backend = _MemoryBackend()
    messages = [
        *_tool_messages(),
        HumanMessage(content="新的问题"),
    ]
    middleware = create_summary_middleware(
        model=_DummyModel(),
        backend=_scoped_backend(backend),
        trigger=("tokens", 100_000),
        keep=("messages", 10),
    )
    captured_messages: list | None = None

    async def handler(request: ModelRequest) -> ModelResponse:
        nonlocal captured_messages
        captured_messages = request.messages
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert isinstance(result, ModelResponse)
    assert captured_messages is not None
    formatted = get_buffer_string(captured_messages)
    assert backend.writes == []
    assert "TOOL_RESULT_SHOULD_NOT_BE_SUMMARIZED" in formatted
    assert "[Tool result saved]" not in formatted


@pytest.mark.unit
@pytest.mark.parametrize("summary_triggered", [False, True], ids=["tool-result-offload-only", "summary"])
async def test_compression_emits_started_and_completed(
    compression_events: list[dict],
    summary_triggered: bool,
) -> None:
    """异步压缩发送完成事件，并区分摘要触发与仅卸载工具结果。"""
    backend = _MemoryBackend()
    captured_messages: list | None = None

    if summary_triggered:
        middleware, large_result = _make_compressing_middleware(backend)
        messages = _compressing_messages(large_result)
    else:
        large_result = "BEGIN\n" + ("raw result payload\n" * 200)
        messages = [
            HumanMessage(content="查资料"),
            AIMessage(content="", tool_calls=[{"id": "call-1", "name": "query_kb", "args": {}}]),
            ToolMessage(content=large_result, tool_call_id="call-1", name="query_kb"),
            HumanMessage(content="继续"),
        ]
        middleware = YuxiSummarizationMiddleware(
            model=_RecordingModel(),
            backend=backend,
            trigger=("tokens", 500),
            keep=("messages", 2),
            token_counter=_content_char_counter,
            tool_result_offload_token_limit=1,
        )
        middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
        middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS

    def handler(request: ModelRequest) -> ModelResponse:
        nonlocal captured_messages
        captured_messages = request.messages
        return ModelResponse(result=[AIMessage(content="ok")])

    async def async_handler(request: ModelRequest) -> ModelResponse:
        return handler(request)

    result = await middleware.awrap_model_call(_model_request(messages), async_handler)

    assert [event["status"] for event in compression_events] == ["started", "completed"]
    if summary_triggered:
        assert isinstance(result, ExtendedModelResponse)
        assert all(event["type"] == "yuxi.context_compression" for event in compression_events)
        completed = compression_events[-1]
        assert isinstance(completed.get("cutoff_index"), int)
        assert completed.get("file_path") is not None
    else:
        assert not isinstance(result, ExtendedModelResponse)
        assert captured_messages is not None
        formatted = get_buffer_string(captured_messages)
        assert "[Tool result saved]" in formatted
        assert "Truncated" in formatted
        assert messages[2].content == large_result


@pytest.mark.unit
async def test_wrap_model_call_truncates_large_write_file_args_only_in_compacted_view() -> None:
    backend = _MemoryBackend()
    large_content = "x" * 5000
    long_path = "/tmp/" + "p" * 2500
    raw_arguments = json.dumps({"file_path": long_path, "content": large_content})
    messages = [
        HumanMessage(content="写文件" + ("y" * 1000)),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call-1",
                    "name": "write_file",
                    "args": {"file_path": long_path, "content": large_content},
                }
            ],
            additional_kwargs={
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "write_file", "arguments": raw_arguments},
                    }
                ]
            },
        ),
        ToolMessage(content="ok", tool_call_id="call-1", name="write_file"),
        HumanMessage(content="继续"),
    ]
    middleware = YuxiSummarizationMiddleware(
        model=_RecordingModel(),
        backend=backend,
        trigger=("tokens", 500),
        keep=("messages", 10),
        token_counter=_content_char_counter,
        tool_arg_max_length=100,
    )
    captured_messages: list | None = None

    async def handler(request: ModelRequest) -> ModelResponse:
        nonlocal captured_messages
        captured_messages = request.messages
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert not isinstance(result, ExtendedModelResponse)
    assert captured_messages is not None
    compact_ai = captured_messages[1]
    assert isinstance(compact_ai, AIMessage)
    assert compact_ai is not messages[1]
    assert compact_ai.tool_calls[0]["args"]["content"].endswith("...(argument truncated for context view)")
    provider_arguments = compact_ai.additional_kwargs["tool_calls"][0]["function"]["arguments"]
    assert json.loads(provider_arguments) == compact_ai.tool_calls[0]["args"]
    assert compact_ai.tool_calls[0]["args"]["file_path"] == long_path
    assert messages[1].tool_calls[0]["args"]["content"] == large_content
    assert messages[1].additional_kwargs["tool_calls"][0]["function"]["arguments"] == raw_arguments


@pytest.mark.unit
async def test_summary_event_reuses_original_preserved_window_on_later_calls() -> None:
    backend = _MemoryBackend()
    old_result = "SAFE\n" + ("PRESERVED_TOOL_RESULT_SHOULD_STAY_INLINE\n" * 200)
    new_result = "NEW_TOOL_RESULT_MUST_STAY_INLINE"
    messages = [
        HumanMessage(content="查资料"),
        AIMessage(content="", tool_calls=[{"id": "call-old", "name": "query_kb", "args": {}}]),
        ToolMessage(content=old_result, tool_call_id="call-old", name="query_kb"),
        AIMessage(content="资料已整理"),
        HumanMessage(content="继续"),
    ]
    middleware = YuxiSummarizationMiddleware(
        model=_RecordingModel(),
        backend=backend,
        trigger=("tokens", 1),
        keep=("messages", 3),
        token_counter=_content_char_counter,
        tool_result_offload_token_limit=1,
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS
    captured: list[str] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        captured.append(get_buffer_string(request.messages))
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert isinstance(result, ExtendedModelResponse)
    assert "[Tool result saved]" in captured[-1]
    assert "Truncated" in captured[-1]

    event = result.command.update["_summarization_event"]
    state_messages = [
        *messages,
        AIMessage(content="ok"),
        HumanMessage(content="继续使用新工具"),
        AIMessage(content="", tool_calls=[{"id": "call-new", "name": "query_kb", "args": {}}]),
        ToolMessage(content=new_result, tool_call_id="call-new", name="query_kb"),
    ]
    middleware._trigger_tokens = 100_000
    later_request = ModelRequest(
        model=_DummyModel(),
        messages=state_messages,
        system_message=None,
        tools=[],
        runtime=SimpleNamespace(context={}, config={}),
        state={"messages": state_messages, "_summarization_event": event},
    )

    later_result = await middleware.awrap_model_call(later_request, handler)

    assert isinstance(later_result, ModelResponse)
    assert "[Tool result saved]" not in captured[-1]
    assert "PRESERVED_TOOL_RESULT_SHOULD_STAY_INLINE" in captured[-1]
    assert new_result in captured[-1]


@pytest.mark.unit
async def test_create_summary_uses_sanitized_messages() -> None:
    backend = _MemoryBackend()
    model = _RecordingModel()
    middleware = YuxiSummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("tokens", 1),
        keep=("messages", 1),
        tool_result_offload_token_limit=0,
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS

    compacted_messages = await middleware._compact_messages(_tool_messages())

    assert await middleware._acreate_summary(compacted_messages) == "summary"

    prompt = model.prompts[0]
    assert "Tool calls omitted from summary input" not in prompt
    assert "[Tool result saved]" in prompt
    assert "最终答案保留" in prompt


@pytest.mark.unit
async def test_offload_history_uses_tool_messages_with_replaced_content() -> None:
    backend = _MemoryBackend()
    middleware = YuxiSummarizationMiddleware(
        model=_DummyModel(),
        backend=backend,
        trigger=("tokens", 1),
        keep=("messages", 1),
        tool_result_offload_token_limit=0,
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS

    compacted_messages = await middleware._compact_messages(_tool_messages())
    path = middleware._offload_to_backend(backend, compacted_messages, "session-test")

    assert path is not None
    assert backend.writes
    tool_result_path = _expected_tool_result_path("TOOL_RESULT_SHOULD_NOT_BE_SUMMARIZED")
    assert (tool_result_path, "TOOL_RESULT_SHOULD_NOT_BE_SUMMARIZED") in backend.writes
    history_content = next(content for write_path, content in backend.writes if write_path != tool_result_path)
    assert "Tool calls omitted from summary input" not in history_content
    assert "[Tool result saved]" in history_content
    assert "最终答案保留" in history_content
    assert f"Full output path: {tool_result_path}" in history_content
    assert "TOOL_RESULT_SHOULD_NOT_BE_SUMMARIZED" not in history_content


def _make_compressing_middleware(
    backend: _MemoryBackend,
    *,
    model: _DummyModel | None = None,
) -> tuple[YuxiSummarizationMiddleware, str]:
    large_result = "BEGIN\n" + ("raw result payload\n" * 200)
    middleware = YuxiSummarizationMiddleware(
        model=model or _RecordingModel(),
        backend=backend,
        trigger=("tokens", 100),
        keep=("messages", 3),
        token_counter=_content_char_counter,
        tool_result_offload_token_limit=1,
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS
    return middleware, large_result


def _compressing_messages(large_result: str) -> list:
    return [
        HumanMessage(content="查资料"),
        AIMessage(content="", tool_calls=[{"id": "call-1", "name": "query_kb", "args": {}}]),
        ToolMessage(content=large_result, tool_call_id="call-1", name="query_kb"),
        AIMessage(content="资料已整理"),
        HumanMessage(content="继续"),
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("backend_type", "model_type", "error_match", "expected_prompt_count", "history_saved"),
    [
        pytest.param(
            _FailingHistoryWriteBackend,
            _RecordingModel,
            "无法保存可恢复的对话历史",
            0,
            False,
            id="history-write-failure",
        ),
        pytest.param(_MemoryBackend, _FailingSummaryModel, "summary failed", 1, True, id="model-error"),
        pytest.param(_MemoryBackend, _EmptySummaryModel, "摘要模型返回空内容", 1, True, id="empty-summary"),
    ],
)
async def test_auto_summary_propagates_failure_and_keeps_run_open(
    compression_events: list[dict],
    backend_type,
    model_type,
    error_match: str,
    expected_prompt_count: int,
    history_saved: bool,
) -> None:
    """写历史失败或摘要失败均阻止下游调用，并让 job hook 接管终态。"""
    backend = backend_type()
    model = model_type()
    middleware, large_result = _make_compressing_middleware(backend, model=model)
    messages = _compressing_messages(large_result)
    handler_calls = 0

    def handler(request: ModelRequest) -> ModelResponse:
        nonlocal handler_calls
        handler_calls += 1
        return ModelResponse(result=[AIMessage(content="ok")])

    async def async_handler(request: ModelRequest) -> ModelResponse:
        return handler(request)

    with pytest.raises(RuntimeError, match=error_match):
        await middleware.awrap_model_call(_model_request(messages), async_handler)

    assert handler_calls == 0
    assert len(model.prompts) == expected_prompt_count
    history_writes = [path for path, _ in backend.writes if path.startswith(VIRTUAL_PATH_CONVERSATION_HISTORY)]
    assert bool(history_writes) is history_saved
    assert [event["status"] for event in compression_events] == ["started", "failed"]


@pytest.mark.unit
async def test_awrap_model_call_emits_nothing_when_summary_not_triggered(compression_events: list[dict]) -> None:
    backend = _MemoryBackend()
    middleware = create_summary_middleware(
        model=_DummyModel(),
        backend=_scoped_backend(backend),
        trigger=("tokens", 100_000),
        keep=("messages", 10),
    )
    messages = [*_tool_messages(), HumanMessage(content="新的问题")]

    async def handler(request: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert not isinstance(result, ExtendedModelResponse)
    assert compression_events == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("preconfigure", "overflow_message"),
    [
        pytest.param("disable_trigger", "context overflow", id="trigger_raised"),
        pytest.param("compaction_only", "context overflow after compaction", id="compaction_only"),
    ],
)
async def test_awrap_model_call_falls_back_to_summary_on_overflow(
    compression_events: list[dict],
    preconfigure: str,
    overflow_message: str,
) -> None:
    backend = _MemoryBackend()
    middleware, large_result = _make_compressing_middleware(backend)
    if preconfigure == "disable_trigger":
        middleware._trigger_tokens = 100_000
    else:
        middleware._trigger_tokens = 500
    messages = _compressing_messages(large_result)
    calls = 0

    async def handler(request: ModelRequest) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ContextOverflowError(overflow_message)
        return ModelResponse(result=[AIMessage(content="ok")])

    result = await middleware.awrap_model_call(_model_request(messages), handler)

    assert isinstance(result, ExtendedModelResponse)
    assert "messages" not in result.command.update
    assert calls == 2
    assert [event["status"] for event in compression_events] == ["started", "completed"]


@pytest.mark.unit
async def test_awrap_model_call_emits_failed_when_handler_raises_after_started(
    compression_events: list[dict],
) -> None:
    backend = _MemoryBackend()
    middleware, large_result = _make_compressing_middleware(backend)
    messages = _compressing_messages(large_result)

    async def handler(request: ModelRequest) -> ModelResponse:
        raise RuntimeError("model boom")

    with pytest.raises(RuntimeError, match="model boom"):
        await middleware.awrap_model_call(_model_request(messages), handler)

    assert middleware.model.prompts
    assert any(path.startswith(VIRTUAL_PATH_CONVERSATION_HISTORY) for path in backend.files)
    statuses = [event["status"] for event in compression_events]
    assert statuses == ["started", "failed"]
    assert "model boom" in compression_events[-1]["error"]


@pytest.mark.unit
def test_summary_sync_entry_rejects_before_any_io() -> None:
    """同步调用明确拒绝，避免跨事件循环使用授权连接池。"""
    backend = _MemoryBackend()
    middleware, large_result = _make_compressing_middleware(backend)
    with pytest.raises(RuntimeError, match="仅支持异步调用"):
        middleware.wrap_model_call(_model_request(_compressing_messages(large_result)), lambda _: None)
    assert backend.writes == []
    assert middleware.model.prompts == []


@pytest.mark.unit
async def test_tool_archive_failure_emits_started_before_failed(compression_events: list[dict]) -> None:
    backend = _FailingWriteBackend()
    middleware, large_result = _make_compressing_middleware(backend)

    async def handler(request: ModelRequest) -> ModelResponse:
        raise AssertionError("模型不得在归档失败后调用")

    with pytest.raises(RuntimeError, match="Failed to write tool result"):
        await middleware.awrap_model_call(_model_request(_compressing_messages(large_result)), handler)
    assert [event["status"] for event in compression_events] == ["started", "failed"]


@pytest.mark.unit
async def test_force_summary_with_insufficient_history_does_not_write_tool_output() -> None:
    backend = _MemoryBackend()
    middleware, large_result = _make_compressing_middleware(backend)
    messages = [HumanMessage(content="查资料"), ToolMessage(content=large_result, tool_call_id="call-1", name="query_kb")]

    update, result = await middleware.aforce_summarize({"messages": messages})

    assert update == {}
    assert result["status"] == "no_op"
    assert result["after_tokens"] == result["before_tokens"]
    assert backend.files == {}


@pytest.mark.unit
async def test_compaction_preserves_and_archives_multimodal_content(tmp_path) -> None:
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    original = [{"type": "text", "text": "原文" * 200}, {"type": "image", "base64": "YWJj", "mime_type": "image/png"}]
    message = ToolMessage(content=original, tool_call_id="image-call", name="read_file", artifact={"source": "original"})
    middleware = YuxiSummarizationMiddleware(
        model=_DummyModel(), backend=backend, trigger=("tokens", 10), keep=("messages", 1), tool_result_offload_token_limit=1
    )
    middleware._large_tool_results_prefix = "/results"

    [compacted] = await middleware._compact_messages([message])

    stored = list((tmp_path / "results").iterdir())
    assert len(stored) == 1
    assert json.loads(stored[0].read_text(encoding="utf-8")) == original
    assert compacted.content[1] == original[1]
    assert compacted.tool_call_id == message.tool_call_id
    assert compacted.artifact == message.artifact
    assert message.content == original


@pytest.mark.unit
async def test_command_receipt_fits_default_summary_budget_after_json_escaping() -> None:
    """控制字符经 JSON 转义后，普通摘要仍可直接保留命令身份与结局。"""
    command_id = "a" * 32

    async def wait(identity, wait_seconds, message_id, call_id):
        """模拟从已授权对话中读到的终态。"""
        assert identity == command_id
        assert wait_seconds == 30
        return CommandResult("exited", "\x01" * 16000, 7)

    tools = create_command_tools(SimpleNamespace(wait=wait), SimpleNamespace(command_timeout_seconds=180))
    tool = next(item for item in tools if item.name == "wait_command")
    message = AIMessage(id="model", content="", tool_calls=[{"name": "wait_command", "args": {}, "id": "wait"}])
    result = await tool.coroutine(SimpleNamespace(tool_call_id="wait", state={"messages": [message]}), command_id)
    assert await _compact_messages([result], _scoped_backend()) == [result]
    value = json.loads(result.content)
    assert value["command_id"] == command_id and value["exit_code"] == 7 and value["truncated"]


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["normal", "overflow", "short-history-overflow"])
@pytest.mark.parametrize("name", ["wait_command", "execute"])
async def test_command_output_stays_out_of_shared_history(mode, name):
    """模型正常读取保留输出，共享归档和超限裁剪只拿回查提示。"""
    backend = _MemoryBackend()
    middleware = YuxiSummarizationMiddleware(
        model=_DummyModel(),
        backend=backend,
        trigger=("tokens", 1),
        keep=("messages", 10 if mode == "short-history-overflow" else 2),
        tool_result_offload_token_limit=0,
    )
    middleware._history_path_prefix = VIRTUAL_PATH_CONVERSATION_HISTORY
    middleware._large_tool_results_prefix = VIRTUAL_PATH_LARGE_TOOL_RESULTS
    messages = []
    for scope in ("old", "recent"):
        command_id = ("a" if scope == "old" else "b") * 32
        call_id = f"call-{scope}"
        result = CommandResult("exited", f"{scope}-private-output-" * 500, 7)
        args = {"command_id": command_id} if name == "wait_command" else {"command": "printf done"}
        ai = AIMessage(id=f"model-{scope}", content="", tool_calls=[{"id": call_id, "name": name, "args": args}])
        commands = SimpleNamespace(wait=AsyncMock(return_value=result), execute=AsyncMock(return_value=(command_id, result)))
        tools = create_command_tools(commands, SimpleNamespace(command_timeout_seconds=180))
        tool = next(item for item in tools if item.name == name)
        receipt = await tool.coroutine(**args, runtime=SimpleNamespace(tool_call_id=call_id, state={"messages": [ai]}))
        assert json.loads(receipt.content)["output"] == result.output[-1024:]
        messages.extend([HumanMessage(content=f"read {scope}"), ai, receipt])

    calls = 0

    async def handler(request: ModelRequest) -> ModelResponse:
        """验证短历史确实在服务端拒绝后缩短回执。"""
        nonlocal calls
        calls += 1
        visible = next(
            message for message in request.messages if isinstance(message, ToolMessage) and message.tool_call_id == "call-recent"
        )
        assert "b" * 32 in visible.content
        if mode == "short-history-overflow" and calls == 1:
            assert "recent-private-output" in visible.content
            raise ContextOverflowError("server context limit")
        assert ("recent-private-output" in visible.content) == (mode == "normal")
        return ModelResponse(result=[AIMessage(content="ok")])

    if mode == "short-history-overflow":
        middleware._trigger_tokens = 100_000
        await middleware.awrap_model_call(_model_request(messages), handler)
        assert calls == 2 and not backend.writes
    else:
        await middleware._awrap_model_call_with_compaction(_model_request(messages), handler, messages, overflow_triggered=mode != "normal")
        [(path, history)] = backend.writes
        assert path.startswith(VIRTUAL_PATH_CONVERSATION_HISTORY)
        assert "a" * 32 in history and "private-output" not in history
    assert "recent-private-output" in messages[-1].content


@pytest.mark.unit
@pytest.mark.parametrize("overflow", [False, True], ids=["large-tool-result", "overflow-tail"])
async def test_compaction_keeps_saved_paths_on_their_original_images(tmp_path, overflow: bool) -> None:
    """压缩合并多个文本块后，落盘路径仍只指向对应的截图。"""
    blocks = [
        {"type": "text", "text": "第一段" * 3000},
        {"type": "text", "text": "第二段"},
        {"type": "image", "base64": "YQ==", "mime_type": "image/png"},
        {"type": "image_url", "image_url": {"url": "https://example.com/unsaved.png"}},
        {"type": "image", "base64": "Yg==", "mime_type": "image/png"},
    ]
    saved = [
        {"index": 2, "path": f"{WORKDIR_PATH}/outputs/tool_media/first.png", "mime_type": "image/png"},
        {"index": 4, "path": f"{WORKDIR_PATH}/outputs/tool_media/second.png", "mime_type": "image/png"},
    ]
    message = ToolMessage(content=blocks, tool_call_id="screenshot", additional_kwargs={SAVED_MEDIA_KEY: saved})

    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    if overflow:
        middleware, _ = _make_compressing_middleware(backend)
        middleware._trigger_tokens = 100_000
        middleware.tool_result_offload_token_limit = None
        history = [HumanMessage("第一轮"), AIMessage("已完成"), HumanMessage("第二轮")]
        call = AIMessage("", tool_calls=[{"name": "observe", "id": "screenshot", "args": {}}])
        attempts = []

        async def handler(request):
            """首次模拟 provider 溢出，记录重试时实际发送的截图消息。"""
            attempts.append(request.messages[-1])
            if len(attempts) == 1:
                raise ContextOverflowError("context overflow")
            return ModelResponse(result=[AIMessage("ok")])

        await middleware.awrap_model_call(_model_request([*history, call, message]), handler)
        _, compacted = attempts
    else:
        [compacted] = await _compact_messages([message], backend, token_limit=1)

    records = compacted.additional_kwargs[SAVED_MEDIA_KEY]
    assert [record["index"] for record in records] == [1, 3]
    assert [(record["path"], compacted.content[record["index"]]) for record in records] == [
        (saved[0]["path"], blocks[2]),
        (saved[1]["path"], blocks[4]),
    ]
    assert [record["index"] for record in message.additional_kwargs[SAVED_MEDIA_KEY]] == [2, 4]


@pytest.mark.unit
async def test_failed_media_archive_aborts_summary_before_model(monkeypatch, compression_events) -> None:
    backend = _MemoryBackend()
    middleware, large_result = _make_compressing_middleware(backend)

    async def failed_media(_backend, messages):
        return messages, 1

    async def handler(_request):
        raise AssertionError("模型不得在媒体归档失败后调用")

    monkeypatch.setattr(middleware, "_aoffload_inline_media", failed_media)
    with pytest.raises(RuntimeError, match="媒体归档失败"):
        await middleware.awrap_model_call(_model_request(_compressing_messages(large_result)), handler)
    assert middleware.model.prompts == []
    assert [event["status"] for event in compression_events] == ["started", "failed"]


@pytest.mark.unit
async def test_cancelled_main_model_emits_failed_after_successful_summary(compression_events) -> None:
    backend = _MemoryBackend()
    middleware, large_result = _make_compressing_middleware(backend)
    entered = asyncio.Event()

    async def handler(_request):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(middleware.awrap_model_call(_model_request(_compressing_messages(large_result)), handler))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert middleware.model.prompts
    assert [event["status"] for event in compression_events] == ["started", "failed"]


@pytest.mark.unit
async def test_summary_budget_handles_short_human_and_huge_single_line():
    model = _RecordingModel()
    model.profile = {"max_input_tokens": 1024, "max_output_tokens": 256}
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1), summary_prompt="Summarize: {messages}"
    )
    messages = [HumanMessage(content="短"), AIMessage(content="a" * 40000), ToolMessage(content="z" * 40000, tool_call_id="call")]
    assert await middleware._acreate_summary(messages) == "summary"
    prompt = model.prompts[0]
    assert "短" in prompt and "z" * 20 in prompt
    assert _byte_token_count(prompt) <= (1024 - 256) * 9 // 10


@pytest.mark.unit
async def test_summary_rejects_instruction_larger_than_budget_before_model_call():
    model = _RecordingModel()
    model.profile = {"max_input_tokens": 512, "max_output_tokens": 128}
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1), summary_prompt="x" * 4000 + "{messages}"
    )
    with pytest.raises(RuntimeError, match="摘要指令超过"):
        await middleware._acreate_summary([HumanMessage(content="hello")])
    assert model.prompts == []


@pytest.mark.unit
async def test_summary_chinese_budget_uses_independent_tokenizer():
    model = _RecordingModel()
    model.profile = {"max_input_tokens": 1024, "max_output_tokens": 256}
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1), summary_prompt="Summarize: {messages}"
    )
    await middleware._acreate_summary([HumanMessage(content="任务目标"), AIMessage(content="知识库内容" * 10000)])
    prompt = model.prompts[0]
    assert "任务目标" in prompt and "知识库内容" in prompt
    assert _byte_token_count(prompt) <= (1024 - 256) * 9 // 10


def _byte_token_count(text: str) -> int:
    """使用离线逐字节分词器核对保守预算，不依赖远程词表。"""
    import tiktoken

    encoding = tiktoken.Encoding(
        name="test-byte", pat_str=r"(?s:.)", mergeable_ranks={bytes([value]): value for value in range(256)}, special_tokens={}
    )
    return len(encoding.encode(text))


@pytest.mark.unit
async def test_summary_sets_output_limit_when_profile_omits_it():
    model = _RecordingModel()
    model.profile = {"max_input_tokens": 8192}
    middleware = YuxiSummarizationMiddleware(model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1))
    assert await middleware._acreate_summary([HumanMessage(content="hello")]) == "summary"
    assert model.output_limit == 2048


@pytest.mark.unit
async def test_summary_unknown_window_uses_bounded_input_and_output():
    model = _RecordingModel()
    model.profile = None
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1), summary_prompt="Summarize: {messages}"
    )
    assert await middleware._acreate_summary([HumanMessage(content="目标"), AIMessage(content="中文" * 10000)]) == "summary"
    assert _byte_token_count(model.prompts[0]) <= 2048
    assert model.output_limit == 1024


@pytest.mark.unit
@pytest.mark.parametrize("overflow_count", [1, 5, 6])
async def test_summary_overflow_retries_with_smaller_history(overflow_count):
    """摘要超长时每次缩减历史，最多额外请求五次。"""

    class Model(_RecordingModel):
        """记录每次实际输入并模拟服务端超长错误。"""

        def invoke(self, prompt, config=None):
            """按设定次数拒绝请求，随后返回摘要。"""
            self.prompts.append(prompt)
            if len(self.prompts) <= overflow_count:
                raise ContextOverflowError("server context limit")
            return SimpleNamespace(text="summary")

    model = Model()
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1), summary_prompt="Summarize: {messages}"
    )
    history = [HumanMessage(content="START " + "history " * 10000 + " END")]
    if overflow_count == 6:
        with pytest.raises(ContextOverflowError, match="server context limit"):
            await middleware._acreate_summary(history)
    else:
        assert await middleware._acreate_summary(history) == "summary"
    assert len(model.prompts) == min(overflow_count + 1, 6)
    sizes = [len(prompt.removeprefix("Summarize: ").encode("utf-8")) for prompt in model.prompts]
    assert all(current <= previous * 4 // 5 for previous, current in zip(sizes, sizes[1:]))
    assert all(prompt.startswith("Summarize: ") and "START" in prompt and "END" in prompt for prompt in model.prompts)
    assert history[0].content.endswith(" END") and len(history[0].content) > 50000


@pytest.mark.unit
@pytest.mark.parametrize("failure", [PermissionError("denied"), ConnectionError("offline"), asyncio.CancelledError()])
async def test_summary_shrink_retry_only_handles_context_overflow(failure):
    """权限、网络和取消不能进入缩减历史的重试。"""

    class Model(_RecordingModel):
        """返回其他类型的模型错误。"""

        def invoke(self, prompt, config=None):
            """记录输入并返回指定错误。"""
            self.prompts.append(prompt)
            raise failure

    model = Model()
    middleware = YuxiSummarizationMiddleware(model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1))
    with pytest.raises(type(failure)):
        await middleware._acreate_summary([HumanMessage(content="history")])
    assert len(model.prompts) == 1


@pytest.mark.unit
async def test_short_summary_history_preserves_original_overflow(monkeypatch):
    """短历史无法容纳截断格式时，保留真实服务端超长错误。"""
    model = _RecordingModel()
    failure = ContextOverflowError("server context limit")

    def overflow(prompt, config=None):
        """保留可比较的服务端错误对象。"""
        model.prompts.append(prompt)
        raise failure

    monkeypatch.setattr(model, "invoke", overflow)
    middleware = YuxiSummarizationMiddleware(
        model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1), summary_prompt="Summarize: {messages}"
    )
    with pytest.raises(ContextOverflowError) as rejected:
        await middleware._acreate_summary([HumanMessage(content="x")])
    assert rejected.value is failure
    assert len(model.prompts) == 1


@pytest.mark.unit
async def test_summary_retry_rechecks_authorization_before_sending(monkeypatch):
    """首次超长后撤销权限，后续摘要请求不得发送。"""
    model = _RecordingModel()

    def overflow(prompt, config=None):
        """模拟首次摘要请求被服务端拒绝。"""
        model.prompts.append(prompt)
        raise ContextOverflowError("server context limit")

    checks = 0

    async def authorize():
        """首次调用后撤销当前请求的权限。"""
        nonlocal checks
        checks += 1
        if checks > 1:
            raise PermissionError("revoked")

    monkeypatch.setattr(model, "invoke", overflow)
    middleware = YuxiSummarizationMiddleware(model=model, backend=_MemoryBackend(), trigger=("tokens", 100), keep=("messages", 1))
    monkeypatch.setattr(middleware, "_authorize_summary_request", authorize)
    with pytest.raises(PermissionError, match="revoked"):
        await middleware._acreate_summary([HumanMessage(content="history " * 10000)])
    assert checks == 2 and len(model.prompts) == 1
