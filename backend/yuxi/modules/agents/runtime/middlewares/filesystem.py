"""Agent 文件工具注册与大结果处理策略。"""

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.filesystem import FilesystemMiddleware, FsToolName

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
    backend: BackendProtocol | None,
) -> FilesystemMiddleware:
    """构造文件系统中间件，按 allowlist 注册文件工具。"""
    return YuxiFilesystemMiddleware(
        backend=backend,
        tool_token_limit_before_evict=tool_token_limit_before_evict,
        tools=list(_AGENT_FS_TOOLS),
    )


class YuxiFilesystemMiddleware(FilesystemMiddleware):
    """在进入模型上下文前处理大工具结果。"""

    def wrap_tool_call(self, request, handler):
        # 知识库文档工具已有分页及引用语义。
        if request.tool_call["name"] == "open_kb_document":
            return handler(request)
        return super().wrap_tool_call(request, handler)

    async def awrap_tool_call(self, request, handler):
        if request.tool_call["name"] == "open_kb_document":
            return await handler(request)
        return await super().awrap_tool_call(request, handler)

    # SDK 会按文件后端的能力过滤同名工具。这里只采用它处理过的消息，保留各中间件注册的工具。
    def wrap_model_call(self, request, handler):
        """整理长消息和媒体内容。"""

        def send_messages(processed):
            """把整理后的消息交给后续中间件。"""
            return handler(request.override(messages=processed.messages))

        return super().wrap_model_call(request, send_messages)

    async def awrap_model_call(self, request, handler):
        """异步整理长消息和媒体内容。"""

        async def send_messages(processed):
            """把整理后的消息交给后续中间件。"""
            return await handler(request.override(messages=processed.messages))

        return await super().awrap_model_call(request, send_messages)
