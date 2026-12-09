"""模型用 execute 启动命令，用 wait_command 读结果，用 stop_command 申请停止。"""

import json
import os
from dataclasses import asdict

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from yuxi.modules.agents.repositories.session_commands import COMMAND_CLAIM_WINDOW_SECONDS
from yuxi.modules.agents.runtime.sandbox.run_commands import EXECUTE_TOOL_NAME, RunCommands, SandboxConsumerUnavailable
from yuxi.shared.errors import ResourceNotFoundError

DEFAULT_EXECUTE_WAIT_SECONDS = 10
MAX_EXECUTE_WAIT_SECONDS = 30
DEFAULT_COMMAND_WAIT_SECONDS = 30
MAX_COMMAND_WAIT_SECONDS = 600
WAIT_COMMAND_TOOL_NAME = "wait_command"
STOP_COMMAND_TOOL_NAME = "stop_command"
COMMAND_ID_PATTERN = r"^[0-9a-f]{32}$"
COMMAND_UNAVAILABLE = "命令不可用"


class ExecuteInput(BaseModel):
    """启动命令并限制运行及首次等待的时长。"""

    command: str = Field(min_length=1, description="Shell command in the current project working directory.")
    timeout: int | None = Field(
        None,
        ge=1,
        le=3600,
        description="Hard execution limit in seconds from process start. Omit to use the deployment default.",
    )
    wait_seconds: int = Field(
        DEFAULT_EXECUTE_WAIT_SECONDS, ge=2, le=MAX_EXECUTE_WAIT_SECONDS, description="Seconds to wait after command acceptance."
    )


@tool(
    EXECUTE_TOOL_NAME,
    args_schema=ExecuteInput,
    description=(
        f"Run a shell command. The sandbox has up to {COMMAND_CLAIM_WINDOW_SECONDS} seconds to accept it. "
        "Omit timeout to use the deployment default. "
        "Returns a command ID, status, output, cursor and exit code if known. "
        "A running command continues after this call returns. "
        "Use wait_command with this ID to read more output, or stop_command to request a stop. "
        "A not_started status means the executor did not take the command. "
        "An unknown status means it may have run and its outcome cannot be confirmed. "
        "Never rerun a command to check its result."
    ),
)
async def execute(
    command: str,
    runtime: ToolRuntime,
    timeout: int | None = None,
    wait_seconds: int = DEFAULT_EXECUTE_WAIT_SECONDS,
) -> ToolMessage:
    """启动原工具调用对应的沙盒命令。"""
    call_id = runtime.tool_call_id
    model_message = _calling_message(runtime)
    if model_message is None:
        return _error(EXECUTE_TOOL_NAME, call_id, "Could not identify the original tool call.")
    commands = RunCommands(runtime.context)
    command_id = commands.command_id(model_message.id, call_id)
    if timeout is None:
        timeout = int(os.environ.get("SANDBOX_EXEC_TIMEOUT_SECONDS", "180"))

    try:
        result = await commands.execute(command_id, command, timeout, wait_seconds)
    except SandboxConsumerUnavailable as exc:
        return _error(EXECUTE_TOOL_NAME, call_id, str(exc))
    except (ResourceNotFoundError, SQLAlchemyError, TimeoutError):
        return _query_error(EXECUTE_TOOL_NAME, call_id, command_id)
    return _command_receipt(EXECUTE_TOOL_NAME, call_id, command_id, asdict(result), request_cursor=0)


class WaitCommandInput(BaseModel):
    """读取对话命令的状态和增量输出。"""

    command_id: str | None = Field(None, pattern=COMMAND_ID_PATTERN, description="Command ID. Omit to list commands.")
    wait_seconds: int = Field(
        DEFAULT_COMMAND_WAIT_SECONDS, ge=2, le=MAX_COMMAND_WAIT_SECONDS, description="Seconds to wait. Ignored when listing commands."
    )
    cursor: int | None = Field(None, ge=0, description="Output offset in Unicode code points. Defaults to the last receipt's next cursor.")


@tool(args_schema=WaitCommandInput)
async def wait_command(
    runtime: ToolRuntime,
    command_id: str | None = None,
    wait_seconds: int = DEFAULT_COMMAND_WAIT_SECONDS,
    cursor: int | None = None,
) -> ToolMessage:
    """Wait for a command to finish or for this call's wait time to expire.

    Read from the last receipt by default. Pass cursor=0 to reread retained output.
    Truncated means earlier output has left the retention window. If output_incomplete
    is true, final output may be missing even when the exit code is known.
    Omit the command ID to immediately list active commands and the 20 most recent completed commands.
    """
    name, call_id = WAIT_COMMAND_TOOL_NAME, runtime.tool_call_id
    commands = RunCommands(runtime.context)
    if command_id is None:
        try:
            listing = await commands.summaries()
        except (SQLAlchemyError, TimeoutError):
            return _error(name, call_id, "Could not list commands. Retry wait_command.")
        return ToolMessage(name=name, tool_call_id=call_id, content=json.dumps(listing, ensure_ascii=False))
    model_message = _calling_message(runtime)
    if model_message is None:
        return _error(name, call_id, "Could not identify the original read.")
    if cursor is None:
        cursor = _read_output_cursor(runtime.state["messages"], model_message, call_id, command_id)
    try:
        result = await commands.wait(command_id, wait_seconds, cursor)
    except ResourceNotFoundError:
        return _error(name, call_id, COMMAND_UNAVAILABLE)
    except ValueError as exc:
        return _error(name, call_id, str(exc), command_id=command_id)
    except (SQLAlchemyError, TimeoutError):
        return _query_error(name, call_id, command_id)
    return _command_receipt(name, call_id, command_id, asdict(result), request_cursor=cursor)


class StopCommandInput(BaseModel):
    """按编号停止同一对话的命令。"""

    command_id: str = Field(pattern=COMMAND_ID_PATTERN, description="Command ID in this conversation.")


@tool(args_schema=StopCommandInput)
async def stop_command(runtime: ToolRuntime, command_id: str) -> ToolMessage:
    """Request a stop for one command in this conversation, including commands from earlier turns.

    Returns its terminal status if known. Otherwise the status stays running with
    cancel_requested=true until the executor confirms the stop.
    """
    name, call_id = STOP_COMMAND_TOOL_NAME, runtime.tool_call_id
    commands = RunCommands(runtime.context)
    try:
        result = await commands.stop(command_id)
    except ResourceNotFoundError:
        return _error(name, call_id, COMMAND_UNAVAILABLE)
    except (SQLAlchemyError, TimeoutError):
        return _query_error(name, call_id, command_id)
    return _command_receipt(name, call_id, command_id, result)


class CommandMiddleware(AgentMiddleware):
    """注册对话命令，沿用统一的工具授权和审批。"""

    tools = [execute, wait_command, stop_command]


def _calling_message(runtime: ToolRuntime) -> AIMessage | None:
    """反查带有稳定编号的原模型消息，工具调用编号仅在该消息内唯一。"""
    call_id = runtime.tool_call_id
    if not call_id:
        return None
    for message in reversed(runtime.state.get("messages", ())):
        if isinstance(message, AIMessage) and any(call.get("id") == call_id for call in message.tool_calls):
            return message if message.id else None
    return None


def _read_output_cursor(messages: list[AnyMessage], model_message: AIMessage, call_id: str, command_id: str) -> int:
    """重放时使用本次调用的原起点。首次读取时使用更早批次最近一次回执的游标。"""
    in_current_batch = True
    for message in reversed(messages):
        if message is model_message:
            in_current_batch = False
            continue
        if not isinstance(message, ToolMessage) or message.status != "success":
            continue
        details = message.artifact
        if not isinstance(details, dict) or details.get("command_id") != command_id:
            continue
        if in_current_batch:
            # 同一批次里的其他工具可能先返回，它们不决定本次读取起点。
            if message.name != WAIT_COMMAND_TOOL_NAME or message.tool_call_id != call_id:
                continue
            cursor = details.get("request_cursor")
        else:
            if message.name not in (EXECUTE_TOOL_NAME, WAIT_COMMAND_TOOL_NAME):
                continue
            cursor = details.get("next_cursor")
        if type(cursor) is int and cursor >= 0:
            return cursor
    return 0


def _error(name: str, call_id: str, message: str, *, command_id: str | None = None) -> ToolMessage:
    """生成可回查的工具错误，保留已知命令编号。"""
    content = json.dumps({"command_id": command_id, "error": message}, ensure_ascii=False) if command_id else message
    return ToolMessage(name=name, tool_call_id=call_id, status="error", content=content)


def _query_error(name: str, call_id: str, command_id: str) -> ToolMessage:
    """查询未确认时允许用同一编号继续查询。"""
    return _error(name, call_id, "Could not confirm command status. Query wait_command with the same command ID.", command_id=command_id)


def _command_receipt(name: str, call_id: str, command_id: str, result: dict, *, request_cursor: int | None = None) -> ToolMessage:
    """以正文提供结果，checkpoint 元数据只保留回查状态和游标。"""
    payload = {**result, "command_id": command_id}
    details = {key: value for key, value in payload.items() if key != "output"}
    if request_cursor is not None:
        details["request_cursor"] = request_cursor
    return ToolMessage(
        name=name,
        tool_call_id=call_id,
        content=json.dumps(payload, ensure_ascii=False),
        artifact=details,
    )
