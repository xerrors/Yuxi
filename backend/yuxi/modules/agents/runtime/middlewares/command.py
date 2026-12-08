"""将沙盒命令注册为 Agent 工具。"""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, Field

from yuxi.modules.agents.runtime.sandbox import UserSandboxBackend


class ExecuteInput(BaseModel):
    """模型只提供命令和超时，用户和工作目录由运行上下文决定。"""

    command: str = Field(description="Shell command to run in the current project working directory.")
    timeout: int | None = Field(default=None, ge=1, le=3600, description="Time limit in seconds. Omit to use the sandbox default.")


@tool(args_schema=ExecuteInput, response_format="content_and_artifact")
async def execute(command: str, runtime: ToolRuntime, timeout: int | None = None) -> tuple[str, dict]:
    """Run a shell command and return combined stdout/stderr and the exit code.

    Use file tools for the Workspace and shared Skills. Use execute for sandbox-only paths such as /tmp.
    """
    context = runtime.context
    sandbox = UserSandboxBackend(uid=context.uid, workdir_path=context.workdir_relative_path)
    result = await sandbox.aexecute(command, timeout=timeout)

    status = "succeeded" if result.exit_code == 0 else "failed"
    content = f"{result.output}\n[Command {status} with exit code {result.exit_code}]"
    if result.truncated:
        content += "\n[Output was truncated due to size limits]"
    return content, {"exit_code": result.exit_code}


class CommandMiddleware(AgentMiddleware):
    """注册命令工具，授权和审批由统一中间件处理。"""

    tools = [execute]
