"""会话快照保存声明配置与默认值，不保存执行身份或展开权限。"""

from types import SimpleNamespace

import pytest

from yuxi.modules.agents.runtime.agent_backends.chatbot.context import ChatBotContext
from yuxi.modules.agents.services.input_config import resolve_agent_context_snapshot
from yuxi.modules.models.providers.cache import model_cache
from yuxi.shared.errors import DomainError, InvalidInputError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("requested_mode, expected_mode", [(None, "default"), ("default", "default"), ("always_trust", "always_trust")])
async def test_snapshot_keeps_defaults_and_resource_intent_without_runtime_identity(monkeypatch, requested_mode, expected_mode):
    """旧智能体审批值与伪造身份被过滤，快照保存会话选择及独立资源列表。"""
    monkeypatch.setattr(
        model_cache,
        "get_model_info",
        lambda spec: SimpleNamespace(model_type="chat"),
    )
    config = {
        "model": "test:model",
        "tools": ["read_file"],
        "skills": "all",
        "uid": "forged",
        "run_id": "forged",
        "tool_approval_mode": "always_trust",
    }
    snapshot = await resolve_agent_context_snapshot(
        None,
        requested_mode,
        SimpleNamespace(backend_id="ChatbotAgent", config_json={"context": config}),
        SimpleNamespace(context_schema=ChatBotContext),
    )
    assert snapshot["max_execution_steps"] == ChatBotContext().max_execution_steps
    assert snapshot["summary_prompt"] == ChatBotContext().summary_prompt
    assert snapshot["model"] == "test:model"
    assert snapshot["skills"] == "all"
    assert snapshot["tool_approval_mode"] == expected_mode
    assert not {"uid", "thread_id", "run_id", "worker_id", "workdir_path"} & snapshot.keys()
    config["tools"].append("write_file")
    assert snapshot["tools"] == ["read_file"]


async def test_snapshot_requires_resolvable_chat_model(monkeypatch):
    """空会话也在创建边界拒绝不存在的模型。"""
    monkeypatch.setattr(model_cache, "get_model_info", lambda spec: None)
    with pytest.raises(DomainError) as error:
        await resolve_agent_context_snapshot(
            None,
            None,
            SimpleNamespace(backend_id="ChatbotAgent", config_json={"context": {"model": "missing:model"}}),
            SimpleNamespace(context_schema=ChatBotContext),
        )
    assert isinstance(error.value, InvalidInputError)
    assert error.value.code == "chat_model_not_found"


async def test_explicit_blank_model_cannot_reset_to_configured_or_system_default():
    """显式空白模型是无效请求，不能复用 Agent 留空选择默认的语义。"""
    from yuxi.modules.agents.services.input_config import resolve_agent_run_model_spec

    with pytest.raises(DomainError) as error:
        await resolve_agent_run_model_spec("   ", "valid:model")
    assert isinstance(error.value, InvalidInputError)
    assert error.value.message == "显式模型标识不能为空"


@pytest.mark.parametrize(
    ("requested", "configured", "expected"),
    [
        (None, None, "personal:default"),
        (None, "", "personal:default"),
        (None, "   ", "personal:default"),
        (None, " agent:model ", "agent:model"),
        ("input:model", "agent:model", "input:model"),
    ],
)
async def test_assistant_model_default_uses_shared_snapshot_path(monkeypatch, requested, configured, expected):
    """所有创建入口共享专用默认值，显式输入和 Agent 配置优先，普通默认无效不影响助理。"""
    from unittest.mock import AsyncMock

    from yuxi.modules.assistant.runtime.graph import Assistant

    monkeypatch.setattr(
        "yuxi.modules.assistant.services.configuration.system_options",
        SimpleNamespace(get=AsyncMock(return_value={"assistant_model": "personal:default", "default_model": "missing:model"})),
    )
    monkeypatch.setattr(model_cache, "get_model_info", lambda spec: SimpleNamespace(model_type="chat") if spec == expected else None)
    agent = SimpleNamespace(
        name="我的助理", backend_id="Assistant", config_json={"context": {"model": configured, "assistant_name": "过时的配置名称"}}
    )
    snapshot = await Assistant().initial_input_snapshot(
        db=None,
        agent_item=agent,
        model_spec=requested,
        tool_approval_mode="always_trust",
    )
    assert snapshot["model"] == expected
    assert snapshot["tool_approval_mode"] == "always_trust"
    assert snapshot["assistant_name"] == "我的助理"


@pytest.mark.parametrize(
    ("requested", "session", "configured", "default", "expected", "error_code"),
    [
        (None, " session:chat ", "agent:chat", "missing", "session:chat", None),
        (None, "   ", " agent:chat ", "missing", "agent:chat", None),
        (" input:chat ", "missing", "missing", "", "input:chat", None),
        ("   ", "session:chat", "agent:chat", "system:chat", None, "invalid_input"),
        (None, None, " ", " ", None, "assistant_model_missing"),
        (None, None, "missing", "system:chat", None, "chat_model_not_found"),
        (None, None, "embedding", "system:chat", None, "chat_model_not_found"),
    ],
)
async def test_effective_assistant_model_priority_and_errors(monkeypatch, requested, session, configured, default, expected, error_code):
    """三个实际消费者共享归一化、优先级与专用缺省错误，显式空白仍拒绝。"""
    from unittest.mock import AsyncMock

    from yuxi.modules.assistant.services import configuration

    options = AsyncMock(return_value={"assistant_model": default, "default_model": "ordinary:chat"})
    monkeypatch.setattr(configuration, "system_options", SimpleNamespace(get=options))
    monkeypatch.setattr(
        model_cache,
        "get_model_info",
        lambda spec: SimpleNamespace(model_type="embedding" if spec == "embedding" else "chat") if spec != "missing" else None,
    )
    arguments = {"requested_model": requested, "session_model": session, "configured_model": configured}
    if error_code:
        with pytest.raises(InvalidInputError) as error:
            await configuration.resolve_assistant_model_spec(**arguments)
        if requested == "   ":
            assert error.value.message == "显式模型标识不能为空"
        else:
            assert error.value.code == error_code
    else:
        assert await configuration.resolve_assistant_model_spec(**arguments) == expected
    if expected or requested is not None or configured in ("missing", "embedding"):
        options.assert_not_awaited()
