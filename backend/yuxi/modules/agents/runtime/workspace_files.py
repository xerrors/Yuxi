"""Agent 文件工具读写 Workspace，只读访问当前用户获授权的共享 Skill。"""

import asyncio
import base64
import re
from pathlib import PurePosixPath

from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import (
    FILE_NOT_FOUND,
    PERMISSION_DENIED,
    BackendProtocol,
    EditResult,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import perform_string_replacement

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.workspace.runtime_files import MAX_FILE_BYTES, RuntimeFiles
from yuxi.modules.workspace.runtime_paths import (
    WORKSPACE_PATH,
    normalize_runtime_path,
    runtime_workdir_path,
)
from yuxi.shared.files import RASTER_IMAGE_EXTENSIONS, sniff_media_type

_IMAGE_EXTENSIONS = {".gif", ".heic", ".heif", ".jpeg", ".jpg", ".png", ".webp"}
_DOCUMENT_EXTENSIONS = {".doc", ".docx", ".pdf", ".ppt", ".pptx", ".xls", ".xlsx"}
# SDK 根据文件后缀拼装媒体块，不能将这些文件的字节解码为普通文本。
_MEDIA_EXTENSIONS = {
    ".3gpp",
    ".aac",
    ".aiff",
    ".avi",
    ".flac",
    ".flv",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".ogg",
    ".wav",
    ".webm",
    ".wmv",
}
_DOCUMENT_READ_ERROR = "read_file does not support PDF or Office documents. Use ocr_parse_file to convert the file to Markdown first."
_BINARY_READ_ERROR = "read_file only supports UTF-8 text and image files. This file type is not supported."
_IMAGE_PREVIEW_MAX_BYTES = 500 * 1024
_SEARCH_MAX_FILE_BYTES = 10 * 1024 * 1024


def create_agent_file_backend(*, uid: str, workdir_path: str) -> CompositeBackend:
    """为图和主动压缩绑定 DeepAgents 的 Workdir 归档目录。"""
    workdir = runtime_workdir_path(workdir_path)
    return CompositeBackend(
        default=WorkspaceFileBackend(uid=uid, workdir_path=workdir_path),
        routes={},
        artifacts_root=f"{workdir}/outputs",
    )


class WorkspaceFileBackend(BackendProtocol):
    """共享 Skill 和 Workspace 共用宿主文件边界，只有 Workspace 可以写入。"""

    def __init__(self, *, uid: str, workdir_path: str | None = None):
        """使用执行者提供的用户身份，写入当前 Workdir 时锚定其目录。"""
        if not str(uid).strip():
            raise ValueError("uid is required")
        self._files = RuntimeFiles(str(uid), workdir_path=workdir_path)
        self._blob_dir = f"{runtime_workdir_path(workdir_path)}/outputs/blobs" if workdir_path else None

    def _is_blob(self, path: str) -> bool:
        parent, _, name = path.rpartition("/")
        return parent == self._blob_dir and re.fullmatch(r"[0-9a-f]{64}", name) is not None

    def read(self, file_path: str, offset: int = 0, limit: int | None = 2000) -> ReadResult:
        """保持 Workspace 文本分页与图片协议。"""
        try:
            path = normalize_runtime_path(file_path)
            if limit is not None and limit <= 0:
                return ReadResult(no_lines_requested=True)
            suffix = PurePosixPath(path).suffix.lower()
            if suffix in _DOCUMENT_EXTENSIONS or suffix in _MEDIA_EXTENSIONS:
                self._files.require_readable_file(path)
                return ReadResult(error=_DOCUMENT_READ_ERROR if suffix in _DOCUMENT_EXTENSIONS else _BINARY_READ_ERROR)
            blob = self._is_blob(path)
            image = suffix in _IMAGE_EXTENSIONS
            content = self._files.read(path, _IMAGE_PREVIEW_MAX_BYTES if image or blob else MAX_FILE_BYTES)
            if image or (blob and sniff_media_type(content) in RASTER_IMAGE_EXTENSIONS):
                return ReadResult(file_data={"content": base64.b64encode(content).decode(), "encoding": "base64"})

            if b"\0" in content:
                return ReadResult(error=_BINARY_READ_ERROR)
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                return ReadResult(error=_BINARY_READ_ERROR)
            lines = text.splitlines(keepends=True)
            start = max(0, offset)
            window = lines[start:] if limit is None else lines[start : start + limit]
            if not window:
                return ReadResult(file_data={"content": "", "encoding": "utf-8"})
            end = start + len(window)
            return ReadResult(
                file_data={"content": "".join(window), "encoding": "utf-8"}, start_line=start + 1, end_line=end, next_offset=end
            )
        except Exception as exc:
            return ReadResult(error=self._file_error(file_path, exc))

    async def aread(self, file_path: str, offset: int = 0, limit: int | None = 2000) -> ReadResult:
        """文件 I/O 收尾完成后才传播协程取消。"""
        return await await_io(asyncio.to_thread(self.read, file_path, offset, limit))

    def write(self, file_path: str, content: str) -> WriteResult:
        """整体发布 UTF-8 文本，覆盖已有文件。"""
        try:
            path = normalize_runtime_path(file_path)
            if not isinstance(content, str):
                raise ValueError("write() only supports text content")
            self._files.write(path, content.encode(), overwrite=True)
            return WriteResult(path=path)
        except Exception as exc:
            return WriteResult(error=self._file_error(file_path, exc))

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """普通 UTF-8 文件替换不增加文件写入串行锁。"""
        try:
            path = normalize_runtime_path(file_path)
            scope = self._files.scope(path)
            content = self._files.workspace.read_authorized_file(scope, MAX_FILE_BYTES).decode("utf-8")
            result = perform_string_replacement(content, old_string, new_string, replace_all=replace_all)
            if isinstance(result, str):
                return EditResult(error=result)
            updated, occurrences = result
            self._files.write(path, updated.encode(), overwrite=True)
            return EditResult(path=path, occurrences=occurrences)
        except Exception as exc:
            return EditResult(error=self._file_error(file_path, exc))

    def ls(self, path: str) -> LsResult:
        """列出当前挂载下的普通文件和目录。"""
        try:
            return LsResult(entries=self._files.list(path))
        except Exception as exc:
            return LsResult(error=self._file_error(path, exc))

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        """在当前挂载内有界扫描匹配的路径。"""
        try:
            path = normalize_runtime_path(path or WORKSPACE_PATH)
            relative_pattern = pattern.lstrip("/")
            prefix = path.strip("/") + "/"
            if relative_pattern.startswith(prefix):
                relative_pattern = relative_pattern[len(prefix) :]
            return GlobResult(matches=self._files.walk(path, relative_pattern))
        except Exception as exc:
            return GlobResult(error=self._file_error(path, exc))

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None, *, max_count: int | None = None) -> GrepResult:
        """在单个普通文件或有界目录中搜索 UTF-8 文本。"""
        try:
            max_count = 1000 if max_count is None else max_count
            if max_count <= 0:
                return GrepResult(error="max_count must be positive")
            path = normalize_runtime_path(path or WORKSPACE_PATH)
            size = self._files.file_size(path)
            entries = self._files.walk(path, glob or "*") if size is None else [{"path": path, "size": size, "is_dir": False}]
            matches = []
            for entry in entries:
                if entry["is_dir"] or entry["size"] > _SEARCH_MAX_FILE_BYTES:
                    continue
                raw = self._files.read(entry["path"], _SEARCH_MAX_FILE_BYTES)
                if b"\0" in raw:
                    continue
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                for number, line in enumerate(text.splitlines(), 1):
                    if pattern in line:
                        if len(matches) == max_count:
                            return GrepResult(matches=matches, truncated=True)
                        matches.append(GrepMatch(path=entry["path"], line=number, text=line))
            return GrepResult(matches=matches)
        except Exception as exc:
            return GrepResult(error=self._file_error(path, exc))

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """批量上传保留逐项结果，大小与路径校验失败如实回传原因。"""
        results = []
        for path, content in files:
            try:
                if not content and self._is_blob(path):
                    raise ValueError("Empty media payload")
                self._files.write(path, content, overwrite=True)
                results.append(FileUploadResponse(path=path, error=None))
            except FileNotFoundError:
                results.append(FileUploadResponse(path=path, error=FILE_NOT_FOUND))
            except ValueError as exc:
                results.append(FileUploadResponse(path=path, error=str(exc) or PERMISSION_DENIED))
            except Exception:
                results.append(FileUploadResponse(path=path, error=PERMISSION_DENIED))
        return results

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """批量下载有界原始字节，缺失与超限不折叠成权限语义。"""
        results = []
        for path in paths:
            try:
                results.append(FileDownloadResponse(path=path, content=self._files.read(path), error=None))
            except FileNotFoundError:
                results.append(FileDownloadResponse(path=path, content=None, error=FILE_NOT_FOUND))
            except ValueError as exc:
                results.append(FileDownloadResponse(path=path, content=None, error=str(exc) or PERMISSION_DENIED))
            except Exception:
                results.append(FileDownloadResponse(path=path, content=None, error=PERMISSION_DENIED))
        return results

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """文件线程收尾后才传播取消。"""
        return await await_io(asyncio.to_thread(self.write, file_path, content))

    async def aedit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """编辑取消不会遗留未完成宿主写入。"""
        return await await_io(asyncio.to_thread(self.edit, file_path, old_string, new_string, replace_all))

    async def als(self, path: str) -> LsResult:
        """目录查询保留实际 I/O 生命周期。"""
        return await await_io(asyncio.to_thread(self.ls, path))

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """搜索取消时等待文件扫描收尾。"""
        return await await_io(asyncio.to_thread(self.glob, pattern, path))

    async def agrep(self, pattern: str, path: str | None = None, glob: str | None = None, *, max_count: int | None = None) -> GrepResult:
        """搜索保持结构化结果。"""
        return await await_io(asyncio.to_thread(self.grep, pattern, path, glob, max_count=max_count))

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """上传取消前完成本次文件 I/O。"""
        return await await_io(asyncio.to_thread(self.upload_files, files))

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """下载取消前关闭文件读取。"""
        return await await_io(asyncio.to_thread(self.download_files, paths))

    @staticmethod
    def _file_error(path: str, exc: Exception) -> str:
        """工具错误只返回虚拟路径及稳定的失败类型。"""
        if isinstance(exc, FileNotFoundError):
            return f"File '{path}' not found"
        if isinstance(exc, FileExistsError):
            return f"File '{path}' already exists"
        if isinstance(exc, IsADirectoryError):
            return f"Path '{path}' is a directory"
        if isinstance(exc, PermissionError):
            return f"Access denied for '{path}'"
        return f"Failed to access '{path}': {type(exc).__name__}"
