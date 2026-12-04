"""Agent 沙盒工具注册与大结果处理策略。"""

from deepagents.backends import CompositeBackend
from deepagents.middleware.filesystem import TOOLS_EXCLUDED_FROM_EVICTION, FilesystemMiddleware, FsToolName

from yuxi.modules.agents.runtime.middlewares.command_tools import create_command_tools, is_command_receipt
from yuxi.modules.agents.runtime.sandbox.run_commands import run_commands

# 知识库工具自带分页。后台命令结果绑定 Thread，不能卸载到共享 Workdir。
_TOOL_RESULT_EVICTION_EXEMPT_TOOLS = frozenset(TOOLS_EXCLUDED_FROM_EVICTION) | {"open_kb_document"}

# 文件工具 allowlist：显式排除 destructive delete。BaseSandbox 自带的默认 delete 会在
# VM 内 rm -rf，没有审批与审计语义；allowlist 是唯一的暴露边界，开放删除前需要独立设计。
_AGENT_FS_TOOLS: tuple[FsToolName, ...] = (
    "ls",
    "read_file",
    "write_file",
    "edit_file",
    "glob",
    "grep",
)


def create_agent_filesystem_middleware(
    tool_token_limit_before_evict: int | None = None,
    *,
    backend: CompositeBackend | None,
) -> FilesystemMiddleware:
    """统一注册文件与命令工具，执行图内为当前 Run 装配对话命令。"""
    commands = run_commands.get() if backend is not None else None
    tools = list(_AGENT_FS_TOOLS)
    if commands is None:
        tools.append("execute")
    middleware = YuxiFilesystemMiddleware(
        backend=backend,
        tool_token_limit_before_evict=tool_token_limit_before_evict,
        tools=tools,
    )
    if commands is not None:
        middleware.tools.extend(create_command_tools(commands, backend.default))
    return middleware


class YuxiFilesystemMiddleware(FilesystemMiddleware):
    """在进入模型上下文前处理大工具结果。"""

    def wrap_tool_call(self, request, handler):
        tool_result = handler(request)

        if request.tool_call["name"] in _TOOL_RESULT_EVICTION_EXEMPT_TOOLS or is_command_receipt(tool_result):
            return tool_result
        if self._tool_token_limit_before_evict is None:
            return tool_result

        return self._intercept_large_tool_result(tool_result)

    async def awrap_tool_call(self, request, handler):
        tool_result = await handler(request)

        if request.tool_call["name"] in _TOOL_RESULT_EVICTION_EXEMPT_TOOLS or is_command_receipt(tool_result):
            return tool_result
        if self._tool_token_limit_before_evict is None:
            return tool_result

        return await self._aintercept_large_tool_result(tool_result)
