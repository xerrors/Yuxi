"""模型命令的启动、状态查询和终态领取。"""

import json
from typing import Annotated

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from pydantic import Field

from yuxi.modules.agents.runtime.sandbox.backend import UserSandboxBackend
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.modules.agents.runtime.sandbox.run_commands import RunCommands

LIST_COMMANDS_TOOL_NAME = "list_commands"
WAIT_COMMAND_TOOL_NAME = "wait_command"
_INTERRUPT_TOOLS = frozenset({"ask_user_question", "wait_inputs", "wait_sessions"})


class ModelCommandMiddleware(AgentMiddleware):
    """提供 execute 和可跨轮领取的 wait_command。"""

    def __init__(self, commands: RunCommands, backend: UserSandboxBackend):
        """注册对话命令工具。"""

        @tool
        async def execute(
            command: Annotated[str, Field(min_length=1)],
            runtime: ToolRuntime,
            timeout: Annotated[int | None, Field(ge=1, le=3600)] = None,
        ) -> ToolMessage:
            """Run a shell command in the current Workdir. Timeout is the hard time limit in seconds.

            If the command is running, do independent work
            or finish this turn. The command continues in this conversation. To report its outcome,
            use list_commands for current status or wait_command with its ID for the result.
            Never rerun a command to check its result. A not_started status means the executor did not take the command.
            """
            model_message = next(
                item
                for item in reversed(runtime.state["messages"])
                if isinstance(item, AIMessage) and any(call["id"] == runtime.tool_call_id for call in item.tool_calls)
            )
            if any(call["name"] in _INTERRUPT_TOOLS for call in model_message.tool_calls):
                return ToolMessage(
                    name="execute",
                    tool_call_id=runtime.tool_call_id,
                    status="error",
                    content="Call execute separately from tools that pause the Run. This request did not start a command.",
                )
            command_id, result = await commands.execute(model_message.id, runtime.tool_call_id, command, timeout, backend)
            return _message("execute", runtime.tool_call_id, command_id, result)

        @tool(WAIT_COMMAND_TOOL_NAME)
        async def wait_command(command_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")], runtime: ToolRuntime) -> ToolMessage:
            """Wait up to 30 seconds for a background command in this conversation. If still running, it continues unchanged."""
            result = await commands.wait(command_id)
            if result is None:
                return ToolMessage(
                    name="wait_command",
                    tool_call_id=runtime.tool_call_id,
                    status="error",
                    content="Command is unavailable in this conversation. This request did not execute a command.",
                )
            return _message("wait_command", runtime.tool_call_id, command_id, result)

        @tool(LIST_COMMANDS_TOOL_NAME)
        async def list_commands() -> str:
            """List this conversation's background commands and recent results without waiting or starting work."""
            items = await commands.summaries()
            return json.dumps(
                [
                    {
                        "command_id": item["command_id"],
                        "command": item["command"][:512],
                        "status": item["status"],
                        "exit_code": item["exit_code"],
                    }
                    for item in items
                ],
                ensure_ascii=False,
            )

        self.tools = [execute, wait_command, list_commands]


def _message(name: str, call_id: str, command_id: str, result: CommandResult) -> ToolMessage:
    """输出命令状态与工具协议身份，保留终态退出码的结构化 artifact。"""
    artifact = {"exit_code": result.exit_code} if result.exit_code is not None else None
    if name == "execute" and result.status == "exited":
        # 快命令继续交给文件系统中间件处理原始正文和大结果卸载。
        status = "succeeded" if result.exit_code == 0 else "failed"
        content = f"{result.output}\n[Command {status} with exit code {result.exit_code}]"
        if result.truncated:
            content += "\n[Output was truncated due to size limits]"
        return ToolMessage(name=name, tool_call_id=call_id, content=content, artifact=artifact)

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
        artifact=artifact,
    )
