from __future__ import annotations

import asyncio
import re
import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.extensions.options import remote_skill_source_policy
from yuxi.modules.extensions.skills.package import is_valid_skill_slug, prepare_skill_snapshot
from yuxi.modules.sandbox.environment import get_sandbox_provider
from yuxi.modules.workspace.errors import FileTransferLimitError
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import ensure_user_workspace
from yuxi.modules.workspace.runtime_paths import WORKSPACE_PATH, workspace_scope_from_runtime_path

ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
CONTROL_SEQUENCE_RE = re.compile(r"\x1B\][^\x07]*(?:\x07|\x1B\\)|\x1B[\(\)][A-Za-z0-9]")
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/(?!\.{1,2}$)[A-Za-z0-9_.-]+$")
GITHUB_HOST = "github.com"
INVALID_SOURCE_MESSAGE = "source 仅支持远程 Skill 来源白名单中的 HTTPS 地址"
_MISSING_SKILL_MESSAGE = "skills CLI 未生成预期的技能目录"
_MAX_REMOTE_SKILL_FILES = 1000
_MAX_REMOTE_SKILL_BYTES = 100 * 1024 * 1024
_MAX_REMOTE_SKILL_ENTRIES = 2000
_MAX_REMOTE_SKILL_DEPTH = 64


async def list_remote_skills(source: str, *, uid: str) -> list[dict[str, str]]:
    """列出允许来源中的可安装 Skill。"""
    policy = await remote_skill_source_policy.get()
    normalized_source = _normalize_source(source, policy["allowed_hosts"])

    async with _RemoteSkillRequest.open(uid) as sandbox:
        output = await sandbox.run(["npx", "-y", "skills", "add", normalized_source, "--list"])

    skills = _parse_available_skills(output)
    if not skills:
        raise ValueError("未发现可安装的 skills")
    return skills


async def stage_remote_skills(
    *,
    source: str,
    skills: list[str],
    uid: str,
    items_dir: Path,
) -> tuple[list[tuple[Path, dict[str, Any]]], list[dict[str, str]]]:
    """暂存到调用方提供的目录，按请求顺序返回包目录、元数据和失败。"""
    policy = await remote_skill_source_policy.get()
    normalized_source = _normalize_source(source, policy["allowed_hosts"])
    if not skills:
        raise ValueError("skills 列表不能为空")

    failures: dict[int, dict[str, str]] = {}
    requests: dict[str, list[int]] = {}
    for index, skill in enumerate(skills):
        try:
            name = _normalize_skill_name(skill)
        except ValueError as exc:
            failures[index] = {"slug": skill, "error": str(exc)}
        else:
            requests.setdefault(name, []).append(index)

    if not requests:
        return [], list(failures.values())

    items: list[tuple[Path, dict[str, Any]]] = []
    seen_slugs: set[str] = set()
    async with _RemoteSkillRequest.open(uid) as sandbox:
        cli_failed = False
        # 每个 runner 请求最多接受 205 个参数，固定参数占用 8 个位置。
        for batch in batched(requests, 98):
            skill_args = [argument for name in batch for argument in ("--skill", name)]
            try:
                await sandbox.run(["npx", "-y", "skills", "add", normalized_source, *skill_args, "-g", "-y", "--copy"])
            except ValueError:
                # 某个包未匹配时 CLI 会失败，其他已经获取的目录仍可使用。
                cli_failed = True

        for name, indices in requests.items():
            item_dir = items_dir / uuid.uuid4().hex
            try:
                item = await sandbox.stage_skill(name, item_dir, seen_slugs=seen_slugs, cli_failed=cli_failed)
            except ValueError as exc:
                for index in indices:
                    failures[index] = {"slug": name, "error": str(exc)}
                continue

            seen_slugs.add(item["slug"])
            items.append((item_dir, item))
            for index in indices[1:]:
                failures[index] = {"slug": name, "error": f"Skill slug 重复: {item['slug']}"}
    return items, [failures[index] for index in sorted(failures)]


async def search_remote_skills(query: str, *, uid: str) -> list[dict[str, str]]:
    """使用 npx skills find <query> 搜索远程 skills。"""
    query_val = str(query or "").strip()
    if not query_val:
        return []
    if any(ch in query_val for ch in ("\n", "\r", "\x00")):
        raise ValueError("搜索关键字包含非法字符")

    async with _RemoteSkillRequest.open(uid) as sandbox:
        output = await sandbox.run(["npx", "-y", "skills", "find", query_val])

    return _parse_search_skills(output)


@dataclass(slots=True)
class _RemoteSkillRequest:
    """在操作者环境执行远程 Skill CLI，临时文件按请求隔离。"""

    uid: str
    home: str

    @classmethod
    @asynccontextmanager
    async def open(cls, uid: str) -> AsyncIterator[_RemoteSkillRequest]:
        """持有本次 CLI 请求的独占目录，等待本次操作结束后回收。"""
        request_id = f"remote-skill-{uuid.uuid4().hex}"
        request_dir = f"/.remote-skills/{request_id}"
        ensure_user_workspace(uid)
        workspace = Workspace(uid)
        try:
            workspace.create_authorized_directory("/", ".remote-skills", root="/")
        except FileExistsError:
            pass
        workspace.create_authorized_directory("/.remote-skills", request_id, root="/")
        try:
            workspace.create_authorized_directory(request_dir, "workspace", root="/")
            yield cls(uid=uid, home=f"{WORKSPACE_PATH}{request_dir}")
        finally:
            await await_io(asyncio.to_thread(workspace.delete_authorized_path, request_dir, root="/"))

    async def run(self, args: list[str]) -> str:
        """执行 Skills CLI，并返回原始命令输出。"""
        return await get_sandbox_provider().fetch_skills(self.uid, self.home, args)

    async def stage_skill(self, name: str, target_dir: Path, *, seen_slugs: set[str], cli_failed: bool) -> dict[str, Any]:
        """将一个包复制到草稿并校验，拒绝后回收该条目的目录。"""
        source_dir = workspace_scope_from_runtime_path(f"{self.home}/.agents/skills/{name}")
        try:
            await await_io(asyncio.to_thread(_copy_skill_from_workspace, Workspace(self.uid), source_dir, target_dir))
        except ValueError as exc:
            raise ValueError("CLI 安装失败" if cli_failed else _MISSING_SKILL_MESSAGE) from exc

        try:
            metadata = prepare_skill_snapshot(target_dir)
            if metadata["slug"] in seen_slugs:
                raise ValueError(f"Skill slug 重复: {metadata['slug']}")
        except Exception as exc:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise ValueError(str(exc)) from exc
        return metadata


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


def _normalize_source(source: str, allowed_hosts: list[str]) -> str:
    value = str(source or "").strip()
    if not value:
        raise ValueError("source 不能为空")
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise ValueError("source 包含非法字符")

    allowed_hosts = {host.strip().lower().rstrip(".") for host in allowed_hosts}
    if GITHUB_REPO_PATTERN.fullmatch(value):
        if GITHUB_HOST not in allowed_hosts:
            raise ValueError(INVALID_SOURCE_MESSAGE)
        return f"https://{GITHUB_HOST}/{value}"

    parsed = urlparse(value)
    try:
        hostname = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        raise ValueError(INVALID_SOURCE_MESSAGE) from None

    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or parsed.query
        or parsed.fragment
        or hostname not in allowed_hosts
    ):
        raise ValueError(INVALID_SOURCE_MESSAGE)

    path = parsed.path.rstrip("/") or "/"
    if hostname == GITHUB_HOST:
        repo_path = path.strip("/")
        if repo_path.endswith(".git"):
            repo_path = repo_path[:-4]
        if not GITHUB_REPO_PATTERN.fullmatch(repo_path):
            raise ValueError(INVALID_SOURCE_MESSAGE)
        return f"https://{GITHUB_HOST}/{repo_path}"

    return parsed._replace(scheme="https", netloc=hostname, path=path).geturl().rstrip("/")


def _normalize_skill_name(skill: str) -> str:
    value = str(skill or "").strip()
    if not is_valid_skill_slug(value):
        raise ValueError("skill 名称不合法")
    return value


def _clean_cli_output(output: str) -> list[str]:
    cleaned = ANSI_ESCAPE_RE.sub("", output or "")
    cleaned = CONTROL_SEQUENCE_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r", "\n")
    normalized_lines: list[str] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        stripped = re.sub(r"^[│┌└◇◒◐◓◑■●]+\s*", "", stripped)
        normalized_lines.append(stripped.strip())
    return normalized_lines


def _parse_available_skills(output: str) -> list[dict[str, str]]:
    lines = _clean_cli_output(output)
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    collecting = False

    for idx, line in enumerate(lines):
        if not collecting:
            if "Available Skills" in line:
                collecting = True
            continue

        if not line:
            continue
        if "Use --skill " in line:
            break
        if not is_valid_skill_slug(line):
            continue
        if line in seen:
            continue

        description = ""
        next_index = idx + 1
        while next_index < len(lines):
            next_line = lines[next_index]
            next_index += 1
            if not next_line:
                continue
            if "Use --skill " in next_line:
                break
            if is_valid_skill_slug(next_line):
                break
            if next_line and next_line[0].isalpha():
                description = next_line
            else:
                continue
            break

        seen.add(line)
        items.append({"name": line, "description": description})

    return items


def _parse_search_skills(output: str) -> list[dict[str, str]]:
    """解析 npx skills find 命令的输出。"""
    lines = _clean_cli_output(output)
    results: list[dict[str, str]] = []
    # 匹配形如 "owner/repo@skill-name [installs]"
    # 例如：vercel-labs/agent-skills@web-design-guidelines 339.3K installs
    pattern = re.compile(r"^([a-zA-Z0-9_\-\.]+/[a-zA-Z0-9_\-\.]+)\@([a-zA-Z0-9_\-\.]+)(?:\s+(.*))?$")
    for line in lines:
        line = line.strip()
        if not line:
            continue
        match = pattern.match(line)
        if match:
            source, name, extra = match.groups()
            installs = extra.strip() if extra else ""
            results.append(
                {
                    "source": source,
                    "name": name,
                    "installs": installs,
                }
            )
    return results
