"""模型命令在异常状态下仍返回可关联的工具结果。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from yuxi.modules.agents.runtime.middlewares.command_tools import create_command_tools
from yuxi.modules.agents.runtime.sandbox import run_commands

pytestmark = pytest.mark.unit


def test_wait_tool_accepts_only_command_id():
    """模型只能通过编号查询，工具协议使用固定的短尾。"""
    wait = create_command_tools(None, None)[1]
    assert set(wait.tool_call_schema.model_json_schema()["properties"]) == {"command_id"}


@pytest.mark.parametrize("missing", ["matching-message", "message-id", "call-id"])
async def test_execute_reports_missing_identity_without_starting(missing):
    """找不到原消息或它的持久身份时，明确回复该调用没有启动命令。"""
    commands = SimpleNamespace(execute=AsyncMock())
    execute = create_command_tools(commands, None)[0]
    message = AIMessage(
        id=None if missing == "message-id" else "checkpoint-message",
        content="",
        tool_calls=[{"id": "call" if missing == "message-id" else "other", "name": "execute", "args": {}}],
    )
    if missing == "call-id":
        del message.tool_calls[0]["id"]
    runtime = SimpleNamespace(state={"messages": [message]}, tool_call_id="call")

    reply = await execute.coroutine("printf done", runtime)

    assert reply.status == "error" and reply.tool_call_id == "call"
    assert "did not start" in reply.content
    commands.execute.assert_not_awaited()


async def test_execute_rejects_missing_runtime_call_id():
    """缺少调用身份时无合法工具结果可返回，也不能启动命令。"""
    commands = SimpleNamespace(execute=AsyncMock())
    execute = create_command_tools(commands, None)[0]
    message = AIMessage(id="checkpoint-message", content="", tool_calls=[{"id": None, "name": "execute", "args": {}}])
    runtime = SimpleNamespace(state={"messages": [message]}, tool_call_id=None)

    with pytest.raises(ValueError, match="执行命令需要工具调用 ID"):
        await execute.coroutine("printf done", runtime)

    commands.execute.assert_not_awaited()


@pytest.mark.parametrize("error", [TimeoutError, PoolTimeoutError])
async def test_wait_reports_initial_read_timeout(monkeypatch, error):
    """首次查询超时时，工具明确提示重试且不会猜测进程状态。"""
    commands = run_commands.RunCommands(run_id="run", worker_id="worker", turn_id="turn", thread_id="thread", uid="user", app_id=None)
    monkeypatch.setattr(commands, "read", AsyncMock(side_effect=error))
    wait = create_command_tools(commands, None)[1]

    reply = await wait.coroutine(SimpleNamespace(tool_call_id="wait-call"), "a" * 32)

    assert reply.status == "error" and reply.tool_call_id == "wait-call"
    assert "Retry wait_command with the same command ID" in reply.content


@pytest.mark.parametrize("missing", ["run", "call"])
def test_retry_rejects_checkpoint_without_original_launch(missing):
    """相邻 Run 或早于工具调用的快照均不能重新驱动模型。"""
    commands = run_commands.RunCommands(run_id="run", worker_id="owner", turn_id="turn", thread_id="thread", uid="user", app_id=None)
    message = AIMessage(id="model", content="", tool_calls=[{"name": "execute", "args": {}, "id": "call"}])
    snapshot = SimpleNamespace(
        metadata={"yuxi_run_id": "other" if missing == "run" else "run"},
        values={"messages": [] if missing == "call" else [message]},
    )
    with pytest.raises(RuntimeError, match="原 Run checkpoint"):
        commands.validate_retry_checkpoint({commands.command_id("model", "call")}, snapshot)
