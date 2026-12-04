"""模型命令的启动、状态查询和终态领取。"""

import json
from typing import Annotated

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from pydantic import Field

from yuxi.modules.agents.runtime.sandbox.backend import UserSandboxBackend
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.modules.agents.runtime.sandbox.run_commands import RunCommands

EXECUTE_TOOL_NAME = "execute"
WAIT_COMMAND_TOOL_NAME = "wait_command"
COMMAND_TOOL_NAMES = frozenset({EXECUTE_TOOL_NAME, WAIT_COMMAND_TOOL_NAME})
_INTERRUPT_TOOLS = frozenset({"ask_user_question", "wait_inputs", "wait_sessions"})


def create_command_tools(commands: RunCommands, backend: UserSandboxBackend) -> list[BaseTool]:
    """为当前 Run 装配沙盒命令的模型工具。"""

    @tool(EXECUTE_TOOL_NAME)
    async def execute(
        command: Annotated[str, Field(min_length=1)],
        runtime: ToolRuntime,
        timeout: Annotated[int | None, Field(ge=1, le=3600)] = None,
    ) -> ToolMessage:
        """Run a shell command in the current Workdir. Timeout is the hard time limit in seconds.

        If the command is running, do independent work
        or finish this turn. The command continues in this conversation. To report its outcome,
        use wait_command with its ID for the result. Omit the ID to list background commands.
        A not_started status means the executor did not take the command. With unknown, the command may have run
        but its outcome cannot be confirmed. Never rerun a command to check its result.
        """
        call_id = runtime.tool_call_id
        if not call_id:
            raise ValueError("执行命令需要工具调用 ID")
        model_message = next(
            (
                item
                for item in reversed(runtime.state.get("messages", ()))
                if isinstance(item, AIMessage) and any(call.get("id") == call_id for call in item.tool_calls)
            ),
            None,
        )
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
        command_id, result = await commands.execute(model_message.id, call_id, command, timeout, backend)
        return _message(EXECUTE_TOOL_NAME, call_id, command_id, result)

    @tool(WAIT_COMMAND_TOOL_NAME)
    async def wait_command(runtime: ToolRuntime, command_id: Annotated[str | None, Field(pattern=r"^[0-9a-f]{32}$")] = None) -> ToolMessage:
        """Wait up to 30 seconds for the specified command. Omit the ID to list background commands in this conversation immediately.

        Returns status, exit code and a short output tail. A running command continues. An unknown outcome means it may have run.
        """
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
        try:
            result = await commands.wait(command_id)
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
    # JSON 会扩展控制字符，短预览也给默认上下文压缩阈值留出余量。
    preview = output[-160:]
    value = {
        "command_id": command_id,
        "status": result.status,
        "output": preview,
        "exit_code": result.exit_code,
        "truncated": (result.truncated if result.output_tail is None else result.tail_truncated) or preview != output,
    }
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
