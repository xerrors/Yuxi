"""模型短等命令工具与最终正文发布约束。"""

import json
from typing import Annotated

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from pydantic import Field

from yuxi.modules.agents.runtime.sandbox.backend import UserSandboxBackend
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.modules.agents.runtime.sandbox.run_commands import DEFERRED_COMMAND_TOOLS_METADATA, PENDING_COMMAND_MODEL_METADATA, RunCommands

# 这些工具会让当前 Run 交出执行权，并触发同 Run 命令清理。
WAIT_COMMAND_TOOL_NAME = "wait_command"
COMMAND_PROTOCOL_RESULT = "yuxi_command_protocol_result"
_INTERRUPT_TOOLS = frozenset({"ask_user_question", "wait_inputs", "wait_sessions"})


class ModelCommandMiddleware(AgentMiddleware):
    """提供 execute 和 wait_command，并在待领期间阻止发布模型正文。"""

    def __init__(self, commands: RunCommands, backend: UserSandboxBackend, *, approval_tools: frozenset[str]):
        """注册模型工具并确定可能暂停 Run 的工具集合。"""
        self.commands = commands
        self.deferred_tools = _INTERRUPT_TOOLS | approval_tools

        @tool
        async def execute(
            command: Annotated[str, Field(min_length=1)],
            runtime: ToolRuntime,
            timeout: Annotated[int | None, Field(ge=1, le=3600)] = None,
        ) -> ToolMessage:
            """Run a shell command in the current Workdir. Timeout is the hard time limit in seconds.

            If the command is starting or running, do independent work and use wait_command
            with its command ID before reporting the result. Never rerun a command to check its result.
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
            command_id, result = await commands.execute(runtime.tool_call_id, command, timeout, backend)
            return _message("execute", runtime.tool_call_id, command_id, result)

        @tool(WAIT_COMMAND_TOOL_NAME)
        async def wait_command(command_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")], runtime: ToolRuntime) -> ToolMessage:
            """Wait briefly for a command started by execute in this Run. Call again if it is starting or running."""
            result = await commands.wait(command_id, runtime.context, backend)
            if result is None:
                return ToolMessage(
                    name="wait_command",
                    tool_call_id=runtime.tool_call_id,
                    status="error",
                    content="Command is unavailable in this Run attempt. This request did not execute a command.",
                )
            return _message("wait_command", runtime.tool_call_id, command_id, result)

        self.tools = [execute, wait_command]

    async def awrap_model_call(self, request, handler):
        """待领期间流仍记录审计，模型必须通过新的工具调用才能继续。"""
        command_id = self.commands.next_outstanding()
        if command_id is None:
            return await handler(request)

        metadata = {
            **(request.model.metadata or {}),
            PENDING_COMMAND_MODEL_METADATA: True,
            DEFERRED_COMMAND_TOOLS_METADATA: sorted(self.deferred_tools),
        }
        # 两次 provider 调用共用一份请求态副本，计量累积后才写回图。
        request = request.override(
            model=request.model.model_copy(update={"metadata": metadata}),
            state=dict(request.state),
            tools=[tool for tool in request.tools if tool.name not in self.deferred_tools],
        )
        response = await handler(request)
        message = response.result[-1]
        if isinstance(message, AIMessage) and any(call["name"] not in self.deferred_tools for call in message.tool_calls):
            return self._strip_draft(response, message)

        tools = [tool for tool in request.tools if tool.name == "wait_command"]
        if not tools:
            raise RuntimeError("当前运行无法领取待处理命令结果")
        instructions = request.system_message.text if request.system_message else ""
        response = await handler(
            request.override(
                tools=tools,
                tool_choice="wait_command",
                system_message=SystemMessage(
                    content=f"{instructions}\n\nCall wait_command now with command_id {command_id}. Use a new tool call."
                ),
            )
        )
        message = response.result[-1]
        if not isinstance(message, AIMessage) or message.invalid_tool_calls or len(message.tool_calls) != 1:
            raise RuntimeError("模型未返回可用的 wait_command 调用，无法确认命令结局")
        call = message.tool_calls[0]
        if call["name"] != "wait_command" or call["args"] != {"command_id": command_id}:
            raise RuntimeError("模型未使用当前待领取的命令 ID")
        previous_ids = {call["id"] for item in request.messages if isinstance(item, AIMessage) for call in item.tool_calls}
        if not call["id"] or call["id"] in previous_ids:
            raise RuntimeError("模型未返回新的 wait_command 工具调用 ID")
        return self._strip_draft(response, message)

    def _strip_draft(self, response, message: AIMessage):
        """保留合法的继续工作调用及 provider 所需的推理协议字段。"""
        content = [
            block
            for block in message.content
            if isinstance(block, dict) and block.get("type") != "text" and block.get("name") not in self.deferred_tools
        ]
        calls = [call for call in message.tool_calls if call["name"] not in self.deferred_tools]
        invalid_calls = [call for call in message.invalid_tool_calls if call["name"] not in self.deferred_tools]
        response.result[-1] = message.model_copy(update={"content": content, "tool_calls": calls, "invalid_tool_calls": invalid_calls})
        return response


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

    value = {
        "command_id": command_id,
        "status": result.status,
        "output": result.output if result.output_tail is None else result.output_tail,
        "exit_code": result.exit_code,
        "truncated": result.truncated if result.output_tail is None else result.tail_truncated,
    }
    return ToolMessage(
        name=name,
        tool_call_id=call_id,
        content=json.dumps(value, ensure_ascii=False),
        artifact=artifact,
        additional_kwargs={COMMAND_PROTOCOL_RESULT: True},
    )
