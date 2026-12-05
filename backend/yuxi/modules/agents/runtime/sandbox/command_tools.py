"""模型命令的启动、状态查询和终态领取。"""

import json
from typing import Annotated

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from pydantic import Field

from yuxi.modules.agents.repositories.session_commands import COMMAND_CLAIM_WINDOW_SECONDS, COMMAND_FOREGROUND_WAIT_SECONDS
from yuxi.modules.agents.runtime.sandbox.backend import UserSandboxBackend
from yuxi.modules.agents.runtime.sandbox.command_result import COMMAND_PREVIEW_CHARS, COMMAND_RESULT_TAIL_CHARS, CommandResult
from yuxi.modules.agents.runtime.sandbox.run_commands import DEFAULT_COMMAND_WAIT_SECONDS, MAX_COMMAND_WAIT_SECONDS, RunCommands

EXECUTE_TOOL_NAME = "execute"
WAIT_COMMAND_TOOL_NAME = "wait_command"
COMMAND_TOOL_NAMES = frozenset({EXECUTE_TOOL_NAME, WAIT_COMMAND_TOOL_NAME})
_INTERRUPT_TOOLS = frozenset({"ask_user_question", "wait_inputs", "wait_sessions"})


def create_command_tools(commands: RunCommands, backend: UserSandboxBackend) -> list[BaseTool]:
    """为当前 Run 装配沙盒命令的模型工具。"""

    @tool(
        EXECUTE_TOOL_NAME,
        description=(
            f"Run a shell command. The sandbox has up to {COMMAND_CLAIM_WINDOW_SECONDS} seconds to accept it. "
            f"Once accepted, wait up to wait_seconds (default {COMMAND_FOREGROUND_WAIT_SECONDS} seconds) for the result. "
            "If still running, return a command ID with output so far and continue in the background in this conversation. "
            "You can do other work or finish this turn while it runs. "
            "Use wait_command with the returned command ID to check its result. "
            "A not_started status means the executor did not take the command. "
            "An unknown status means it may have run and its outcome cannot be confirmed. "
            "Never rerun a command to check its result."
        ),
    )
    async def execute(
        command: Annotated[str, Field(min_length=1, description="Shell command string to run in the current project working directory.")],
        runtime: ToolRuntime,
        timeout: Annotated[
            int | None,
            Field(
                ge=1,
                le=3600,
                description=(
                    "Hard execution limit in seconds (1 to 3600), including after the command moves to the background. "
                    f"Omit or pass null to use this deployment's default of {backend.command_timeout_seconds} seconds."
                ),
            ),
        ] = None,
        wait_seconds: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_COMMAND_WAIT_SECONDS,
                description=(
                    f"Seconds to wait after acceptance, 1 to {MAX_COMMAND_WAIT_SECONDS}, default {COMMAND_FOREGROUND_WAIT_SECONDS}. "
                    f"The separate {COMMAND_CLAIM_WINDOW_SECONDS}-second acceptance window comes first. "
                    "Expiry returns an ID and available output. The command keeps running until it exits or hits timeout."
                ),
            ),
        ] = COMMAND_FOREGROUND_WAIT_SECONDS,
    ) -> ToolMessage:
        """启动原工具调用对应的沙盒命令。"""
        call_id = runtime.tool_call_id
        if not call_id:
            raise ValueError("执行命令需要工具调用 ID")
        model_message = _calling_message(runtime)
        if model_message is None or not model_message.id:
            return _error(
                EXECUTE_TOOL_NAME,
                call_id,
                "Could not identify the original tool call. This request did not start a command.",
            )
        if any(call["name"] in _INTERRUPT_TOOLS for call in model_message.tool_calls):
            return _error(
                EXECUTE_TOOL_NAME,
                call_id,
                "Call execute separately from tools that pause the Run. This request did not start a command.",
            )
        command_id, result = await commands.execute(model_message.id, call_id, command, timeout, backend, wait_seconds)
        return _message(EXECUTE_TOOL_NAME, call_id, command_id, result)

    @tool(
        WAIT_COMMAND_TOOL_NAME,
        description=(
            f"Wait for a command in this conversation, up to {DEFAULT_COMMAND_WAIT_SECONDS} seconds by default. "
            f"output contains only new output since the last receipt, up to {COMMAND_PREVIEW_CHARS} characters. "
            "truncated means older new output was dropped. "
            f"Terminal receipts also include result_tail (last {COMMAND_RESULT_TAIL_CHARS} characters) "
            "and the exit code if known, including when read again in a later turn. "
            "A running command continues after this call returns. An unknown outcome means the command may have run. "
            "Omit the ID to list active and recent background commands without waiting for them to finish."
        ),
    )
    async def wait_command(
        runtime: ToolRuntime,
        command_id: Annotated[
            str | None,
            Field(
                pattern=r"^[0-9a-f]{32}$",
                description=(
                    "32-character lowercase hexadecimal ID returned by execute or wait_command in the current conversation. "
                    "Omit or pass null to list active and recent background commands."
                ),
            ),
        ] = None,
        wait_seconds: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_COMMAND_WAIT_SECONDS,
                description=(
                    f"Maximum seconds to wait for the specified command, from 1 to {MAX_COMMAND_WAIT_SECONDS}. "
                    f"Defaults to {DEFAULT_COMMAND_WAIT_SECONDS} seconds. "
                    "If it is still running, return its status and let it continue. "
                    "This does not change its execution timeout. Ignored when listing commands without a command_id."
                ),
            ),
        ] = DEFAULT_COMMAND_WAIT_SECONDS,
    ) -> ToolMessage:
        """读取同一对话的原命令结果或列出后台命令。"""
        if command_id is None:
            items = await commands.summaries()
            listing = [
                {
                    "command_id": item["command_id"],
                    "command": item["command"][:512],
                    "status": item["status"],
                    "exit_code": item["exit_code"],
                }
                for item in items
            ]
            return ToolMessage(
                name=WAIT_COMMAND_TOOL_NAME, tool_call_id=runtime.tool_call_id, content=json.dumps(listing, ensure_ascii=False)
            )
        model_message = _calling_message(runtime)
        if model_message is None or not model_message.id:
            return _error(WAIT_COMMAND_TOOL_NAME, runtime.tool_call_id, "Could not identify the original read. Retry wait_command.")
        try:
            result = await commands.wait(command_id, wait_seconds, model_message.id, runtime.tool_call_id)
        except TimeoutError:
            return _error(
                WAIT_COMMAND_TOOL_NAME,
                runtime.tool_call_id,
                "Timed out reading command status. Retry wait_command with the same command ID.",
            )
        if result is None:
            return _error(
                WAIT_COMMAND_TOOL_NAME,
                runtime.tool_call_id,
                "Command is unavailable in this conversation. This request did not execute a command.",
            )
        return _message(WAIT_COMMAND_TOOL_NAME, runtime.tool_call_id, command_id, result)

    return [execute, wait_command]


def _calling_message(runtime):
    """工具调用编号只在发出它的模型消息内有唯一性。"""
    return next(
        (
            item
            for item in reversed(runtime.state.get("messages", ()))
            if isinstance(item, AIMessage) and any(call.get("id") == runtime.tool_call_id for call in item.tool_calls)
        ),
        None,
    )


def _error(name: str, call_id: str, content: str) -> ToolMessage:
    """返回与原工具调用对应的错误。"""
    return ToolMessage(name=name, tool_call_id=call_id, status="error", content=content)


def _message(name: str, call_id: str, command_id: str | None, result: CommandResult) -> ToolMessage:
    """输出命令状态与工具协议身份，保留终态退出码的结构化 artifact。"""
    if command_id is None:
        # 快命令继续交给文件系统中间件处理原始正文和大结果卸载。
        status = "succeeded" if result.exit_code == 0 else "failed"
        content = f"{result.output}\n[Command {status} with exit code {result.exit_code}]"
        if result.truncated:
            content += "\n[Output was truncated due to size limits]"
        return ToolMessage(name=name, tool_call_id=call_id, content=content, artifact={"exit_code": result.exit_code})

    output = result.output if result.output_tail is None else result.output_tail
    preview = output[-COMMAND_PREVIEW_CHARS:]
    value = {
        "command_id": command_id,
        "status": result.status,
        "output": preview,
        "exit_code": result.exit_code,
        "truncated": (result.truncated if result.output_tail is None else result.tail_truncated) or preview != output,
    }
    if result.result_tail is not None:
        value["result_tail"] = result.result_tail
    return ToolMessage(
        name=name,
        tool_call_id=call_id,
        content=json.dumps(value, ensure_ascii=False),
        artifact={"command_id": command_id, "status": result.status, "exit_code": result.exit_code},
    )


def is_command_receipt(message) -> bool:
    """识别对话私有回执，普通 execute 的同步输出沿用文件卸载。"""
    return isinstance(message, ToolMessage) and (
        message.name == WAIT_COMMAND_TOOL_NAME
        or (message.name == EXECUTE_TOOL_NAME and isinstance(message.artifact, dict) and "command_id" in message.artifact)
    )
