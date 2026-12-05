"""模型命令在异常状态下仍返回可关联的工具结果。"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from yuxi.modules.agents.runtime.sandbox import run_commands
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.modules.agents.runtime.sandbox.command_tools import create_command_tools

pytestmark = pytest.mark.unit


@pytest.fixture
def backend():
    """提供工具注册读取的部署默认值。"""
    return SimpleNamespace(command_timeout_seconds=180)


@pytest.mark.parametrize("timeout_seconds", [180, 75])
def test_execute_tool_exposes_effective_timeout_and_wait(timeout_seconds):
    """模型收到真实部署的硬超时，以及独立的首次等待时限。"""
    backend = SimpleNamespace(command_timeout_seconds=timeout_seconds)
    execute = convert_to_openai_tool(create_command_tools(None, backend)[0])["function"]
    parameters = execute["parameters"]["properties"]

    assert "project working directory" in parameters["command"]["description"]
    assert f"{timeout_seconds} seconds" in parameters["timeout"]["description"]
    assert "Hard execution limit" in parameters["timeout"]["description"]
    assert "30 seconds" in execute["description"]
    assert parameters["wait_seconds"]["default"] == 10
    assert parameters["wait_seconds"]["minimum"] == 1 and parameters["wait_seconds"]["maximum"] == 300
    assert "after acceptance" in parameters["wait_seconds"]["description"]
    assert "timeout" in parameters["wait_seconds"]["description"]
    assert "continue in the background" in execute["description"]


def test_wait_tool_exposes_id_and_wait_seconds(backend):
    """模型可以查询指定命令并选择等待时间。"""
    wait = convert_to_openai_tool(create_command_tools(None, backend)[1])["function"]
    parameters = wait["parameters"]["properties"]

    assert set(parameters) == {"command_id", "wait_seconds"}
    assert "current conversation" in parameters["command_id"]["description"]
    assert "Omit or pass null" in parameters["command_id"]["description"]
    assert "30 seconds" in wait["description"]
    assert "160 characters" in wait["description"]
    assert parameters["wait_seconds"]["default"] == 30
    assert parameters["wait_seconds"]["minimum"] == 1
    assert parameters["wait_seconds"]["maximum"] == 300
    assert "execution timeout" in parameters["wait_seconds"]["description"]


def wait_runtime(call_id):
    """用真实消息身份构造一次等待调用。"""
    message = AIMessage(id="model", content="", tool_calls=[{"name": "wait_command", "args": {}, "id": call_id}])
    return SimpleNamespace(tool_call_id=call_id, state={"messages": [message]})


async def test_wait_tool_passes_requested_time_or_lists_without_waiting(backend):
    """自定义等待只用于按编号查询，省略时仍等待 30 秒。"""
    commands = SimpleNamespace(wait=AsyncMock(return_value=CommandResult("running")), summaries=AsyncMock(return_value=[]))
    wait = create_command_tools(commands, backend)[1]
    runtime = wait_runtime("call")
    identity = "a" * 32
    await wait.coroutine(runtime, identity)
    commands.wait.assert_awaited_once_with(identity, 30, "model", "call")
    commands.wait.reset_mock()
    await wait.coroutine(runtime, identity, wait_seconds=2)
    commands.wait.assert_awaited_once_with(identity, 2, "model", "call")
    commands.wait.reset_mock()
    reply = await wait.coroutine(runtime, wait_seconds=90)
    assert reply.content == "[]"
    commands.wait.assert_not_awaited()


@pytest.mark.parametrize("missing", ["matching-message", "message-id", "call-id"])
async def test_execute_reports_missing_identity_without_starting(missing, backend):
    """找不到原消息或它的持久身份时，明确回复该调用没有启动命令。"""
    commands = SimpleNamespace(execute=AsyncMock())
    execute = create_command_tools(commands, backend)[0]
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


async def test_execute_rejects_missing_runtime_call_id(backend):
    """缺少调用身份时无合法工具结果可返回，也不能启动命令。"""
    commands = SimpleNamespace(execute=AsyncMock())
    execute = create_command_tools(commands, backend)[0]
    message = AIMessage(id="checkpoint-message", content="", tool_calls=[{"id": None, "name": "execute", "args": {}}])
    runtime = SimpleNamespace(state={"messages": [message]}, tool_call_id=None)

    with pytest.raises(ValueError, match="执行命令需要工具调用 ID"):
        await execute.coroutine("printf done", runtime)

    commands.execute.assert_not_awaited()


@pytest.mark.parametrize("error", [TimeoutError, PoolTimeoutError])
async def test_wait_reports_initial_read_timeout(monkeypatch, error, backend):
    """首次查询超时时，工具明确提示重试且不会猜测进程状态。"""
    commands = run_commands.RunCommands(run_id="run", worker_id="worker", turn_id="turn", thread_id="thread", uid="user", app_id=None)
    monkeypatch.setattr(run_commands.pg_manager, "get_async_session_context", Mock(side_effect=error))
    wait = create_command_tools(commands, backend)[1]

    reply = await wait.coroutine(wait_runtime("wait-call"), "a" * 32)

    assert reply.status == "error" and reply.tool_call_id == "wait-call"
    assert "Retry wait_command with the same command ID" in reply.content


async def test_running_receipt_survives_slow_database_read(monkeypatch):
    """等待到期后，正常的数据库往返仍可交付已授权的新增输出。"""
    commands = run_commands.RunCommands(run_id="run", worker_id="worker", turn_id="turn", thread_id="thread", uid="user", app_id=None)

    @asynccontextmanager
    async def session():
        yield None

    async def read(*args, deliver_running):
        await asyncio.sleep(0.075)
        return CommandResult("running", "new") if deliver_running else None

    monkeypatch.setattr(run_commands.pg_manager, "get_async_session_context", session)
    monkeypatch.setattr(run_commands.SessionCommandRepository, "read_new_output", read)
    assert await commands.wait("a" * 32, 1) == CommandResult("running", "new")
