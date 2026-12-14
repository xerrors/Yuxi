"""沙盒的 Skills CLI 适配。按请求隔离目录，复制已选包后清理中间文件。"""

import asyncio
import re
import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.extensions.skills.package import is_valid_skill_slug
from yuxi.modules.workspace.errors import FileTransferLimitError
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import ensure_user_workspace

ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
CONTROL_SEQUENCE_RE = re.compile(r"\x1B\][^\x07]*(?:\x07|\x1B\\)|\x1B[\(\)][A-Za-z0-9]")
_MISSING_SKILL_MESSAGE = "skills CLI 未生成预期的技能目录"
_MAX_REMOTE_SKILL_FILES = 1000
_MAX_REMOTE_SKILL_BYTES = 100 * 1024 * 1024
_MAX_REMOTE_SKILL_ENTRIES = 2000
_MAX_REMOTE_SKILL_DEPTH = 64
REQUEST_PATTERN = re.compile(r"remote-skill-[0-9a-f]{32}")
BATCH_SIZE = 100


class SkillFileUnavailable(ValueError):
    """CLI 因一个远端文件读取失败而中断批次。"""


def cli_output(result: dict) -> str:
    """只识别明确的单文件失败，避免对认证、连接和超时错误放大请求。"""
    output = result.get("output")
    if isinstance(output, str) and result.get("truncated") is False:
        if result.get("exit_code") == 0:
            return output
        if "[SKILLS_WELLKNOWN_FILE_FETCH_FAILED]" in output:
            raise SkillFileUnavailable("远端 Skill 文件不可用")
    raise ValueError("skills CLI 执行失败，请检查来源或稍后重试")


def cleanup_request_workspace(uid: str, request_id: str) -> None:
    """请求完成或失联进程停止后只清理本次下载目录，允许重复执行。"""
    if REQUEST_PATTERN.fullmatch(request_id):
        with suppress(FileNotFoundError):
            Workspace(uid).delete_authorized_path(f"/.remote-skills/{request_id}", root="/.remote-skills")


@asynccontextmanager
async def request_workspace(uid: str) -> AsyncIterator[str]:
    """建立独占目录，在最后一次文件操作完成后回收。"""
    request_id = f"remote-skill-{uuid.uuid4().hex}"
    ensure_user_workspace(uid)
    workspace = Workspace(uid)
    with suppress(FileExistsError):
        workspace.create_authorized_directory("/", ".remote-skills", root="/")
    workspace.create_authorized_directory("/.remote-skills", request_id, root="/")
    try:
        workspace.create_authorized_directory(f"/.remote-skills/{request_id}", "workspace", root="/")
        yield request_id
    finally:
        await await_io(asyncio.to_thread(cleanup_request_workspace, uid, request_id))


async def copy_packages(uid: str, request_id: str, targets: dict[str, Path]) -> dict[str, str]:
    """逐个暂存选中的包，返回无法安全复制的条目，保留成功包。"""
    if not REQUEST_PATTERN.fullmatch(request_id):
        raise ValueError("Skill 获取路径非法")
    workspace = Workspace(uid)
    errors = {}
    for name, target in targets.items():
        if not is_valid_skill_slug(name):
            errors[name] = "Skill 获取路径非法"
            continue
        source = f"/.remote-skills/{request_id}/.agents/skills/{name}"
        try:
            await await_io(asyncio.to_thread(_copy_skill_from_workspace, workspace, source, target))
        except ValueError:
            errors[name] = _MISSING_SKILL_MESSAGE
    return errors


def _copy_skill_from_workspace(workspace: Workspace, source_dir: str, target_dir: Path) -> None:
    """分块复制请求目录中的普通文件，失败时只清理本次新建的目标。"""
    target_dir.mkdir(parents=True, exist_ok=False)
    pending = [(source_dir, target_dir, 0)]
    entries_seen = files_copied = bytes_copied = 0
    try:
        while pending:
            directory, target, depth = pending.pop()
            if depth > _MAX_REMOTE_SKILL_DEPTH:
                raise ValueError(f"Skill 目录嵌套层级超过限制（最多 {_MAX_REMOTE_SKILL_DEPTH} 层）")
            try:
                entries = workspace.list_authorized_directory(directory, root=source_dir)
            except (OSError, ValueError) as exc:
                raise ValueError(f"无法读取 Workspace 目录: {directory}") from exc
            entries_seen += len(entries)
            if entries_seen > _MAX_REMOTE_SKILL_ENTRIES:
                raise ValueError(f"Skill 目录条目数超过限制（最多 {_MAX_REMOTE_SKILL_ENTRIES} 个条目）")

            for entry in entries:
                name = entry["name"]
                source_path = f"{directory}/{name}"
                target_path = target / name
                if entry["is_dir"]:
                    pending.append((source_path, target_path, depth + 1))
                    continue
                if files_copied >= _MAX_REMOTE_SKILL_FILES:
                    raise ValueError(f"Skill 目录文件数超过限制（最多 {_MAX_REMOTE_SKILL_FILES} 个文件）")

                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.touch(exist_ok=False)
                try:
                    bytes_copied += workspace.download_authorized_file_to_path(
                        source_path, str(target_path), _MAX_REMOTE_SKILL_BYTES - bytes_copied
                    )
                except FileTransferLimitError as exc:
                    raise ValueError("Skill 目录总大小超过限制（最多 100 MiB）") from exc
                except (FileNotFoundError, PermissionError, IsADirectoryError, ValueError) as exc:
                    raise ValueError(f"无法复制 Workspace 文件: {source_path}") from exc
                files_copied += 1

        if not files_copied:
            raise ValueError(_MISSING_SKILL_MESSAGE)
    except BaseException:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise


def _cli_lines(output: str) -> list[str]:
    """去除终端颜色，保留列表中名称与说明的缩进差异。"""
    return CONTROL_SEQUENCE_RE.sub("", ANSI_ESCAPE_RE.sub("", output)).splitlines()


def parse_available_skills(output: str) -> list[dict[str, str]]:
    """只读 Available Skills 中的包名及首行说明，忽略分组标题和文件数。"""
    items: dict[str, str] = {}
    current = None
    collecting = False
    for line in _cli_lines(output):
        if not collecting:
            collecting = line.strip(" ◇") == "Available Skills"
        elif line.startswith("└"):
            break
        elif line.startswith("│      "):
            if current and line.strip(" │"):
                items[current] = line.strip(" │")
                current = None
        elif line.startswith("│    "):
            name = line.strip(" │")
            current = name if is_valid_skill_slug(name) and name not in items else None
            if current:
                items[current] = ""
    return [{"name": name, "description": description} for name, description in items.items()]


def parse_search_skills(output: str) -> list[dict[str, str]]:
    """提取 skills find 的来源、名称和可选安装次数。"""
    entry = re.compile(r"([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)@([a-zA-Z0-9_.-]+)(?:\s+(.*))?")
    return [
        {"source": hit[1], "name": hit[2], "installs": hit[3] or ""}
        for line in _cli_lines(output)
        if (hit := entry.fullmatch(line.strip()))
    ]
