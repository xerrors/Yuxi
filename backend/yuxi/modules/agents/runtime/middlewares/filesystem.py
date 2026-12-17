"""Agent 文件工具注册与大结果处理策略。"""

import base64
import hashlib
from dataclasses import dataclass

from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import BackendProtocol, WriteResult
from deepagents.middleware.filesystem import FilesystemMiddleware, FsToolName
from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY, _resolve_cutoff_index
from langchain_core.messages import ToolMessage

from yuxi.shared.files import RASTER_IMAGE_EXTENSIONS, sniff_media_type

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
        offload_binary_content=isinstance(backend, CompositeBackend) and backend.artifacts_root != "/",
    )


def _read_image(result):
    """SDK 将无后缀图片标为通用文件。转存前按文件头还原图片类型。"""
    if not isinstance(result, ToolMessage) or result.additional_kwargs.get("read_file_media_type") != "application/octet-stream":
        return result
    block = result.content[0]
    mime = sniff_media_type(base64.b64decode(block["base64"][:44]))
    if mime not in RASTER_IMAGE_EXTENSIONS:
        return result
    return result.model_copy(
        update={
            "content": [{**block, "type": "image", "mime_type": mime}],
            "additional_kwargs": {**result.additional_kwargs, "read_file_media_type": mime},
        }
    )


def _active_request(request):
    """只恢复摘要分界点之后的媒体，保留原始消息位置供摘要中间件计算。"""
    event = request.state.get(SUMMARIZATION_EVENT_KEY)
    if not isinstance(event, dict) or not isinstance(event.get("cutoff_index"), int) or "summary_message" not in event:
        return request, []
    cutoff = _resolve_cutoff_index(request.messages, event)
    if not 0 < cutoff <= len(request.messages):
        return request, []
    state = request.state
    if history := state.get("messages"):
        state = {**state, "messages": history[_resolve_cutoff_index(history, event) :]}
    return request.override(messages=request.messages[cutoff:], state=state), request.messages[:cutoff]


@dataclass
class ToolResultWriter(BackendProtocol):
    """仅用于 SDK 转存大结果。跨轮或跨会话复用调用 ID 时，按正文区分文件。"""

    backend: BackendProtocol

    @staticmethod
    def _path(file_path: str, content: str) -> str:
        directory, name = file_path.rsplit("/", 1)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return f"{directory}/{digest}/{name}"

    def write(self, file_path: str, content: str) -> WriteResult:
        """由原后端校验路径并返回预览要引用的实际文件。"""
        return self.backend.write(self._path(file_path, content), content)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """异步转存和同步转存使用相同的路径规则。"""
        return await self.backend.awrite(self._path(file_path, content), content)


class YuxiFilesystemMiddleware(FilesystemMiddleware):
    """在进入模型上下文前处理大工具结果。"""

    def _process_large_message(self, message, resolved_backend):
        return super()._process_large_message(message, ToolResultWriter(resolved_backend))

    async def _aprocess_large_message(self, message, resolved_backend):
        return await super()._aprocess_large_message(message, ToolResultWriter(resolved_backend))

    def wrap_tool_call(self, request, handler):
        # 知识库文档工具已有分页及引用语义。
        if request.tool_call["name"] == "open_kb_document":
            return handler(request)
        if request.tool_call["name"] == "read_file":
            return super().wrap_tool_call(request, lambda req: _read_image(handler(req)))
        return super().wrap_tool_call(request, handler)

    async def awrap_tool_call(self, request, handler):
        if request.tool_call["name"] == "open_kb_document":
            return await handler(request)
        if request.tool_call["name"] == "read_file":

            async def read(req):
                return _read_image(await handler(req))

            return await super().awrap_tool_call(request, read)
        return await super().awrap_tool_call(request, handler)

    # SDK 会按文件后端的能力过滤同名工具。这里只采用它处理过的消息，保留各中间件注册的工具。
    def wrap_model_call(self, request, handler):
        """整理长消息和媒体内容。"""

        active, archived = _active_request(request)

        def send_messages(processed):
            """把整理后的消息交给后续中间件。"""
            return handler(request.override(messages=archived + processed.messages))

        return super().wrap_model_call(active, send_messages)

    async def awrap_model_call(self, request, handler):
        """异步整理长消息和媒体内容。"""

        active, archived = _active_request(request)

        async def send_messages(processed):
            """把整理后的消息交给后续中间件。"""
            return await handler(request.override(messages=archived + processed.messages))

        return await super().awrap_model_call(active, send_messages)
