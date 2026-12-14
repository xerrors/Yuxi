"""远程 Skill 的来源准入与安装草稿校验。"""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from yuxi.modules.extensions.options import remote_skill_source_policy
from yuxi.modules.extensions.skills.package import is_valid_skill_slug, prepare_skill_snapshot
from yuxi.modules.sandbox.client import SandboxClient

GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/(?!\.{1,2}$)[A-Za-z0-9_.-]+$")
GITHUB_HOST = "github.com"
INVALID_SOURCE_MESSAGE = "source 仅支持远程 Skill 来源白名单中的 HTTPS 地址"


async def list_remote_skills(source: str, *, uid: str) -> list[dict[str, str]]:
    """列出允许来源中的可安装 Skill。"""
    policy = await remote_skill_source_policy.get()
    return await SandboxClient().list_skills(uid, _normalize_source(source, policy["allowed_hosts"]))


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
    targets = {name: items_dir / uuid.uuid4().hex for name in requests}
    errors = await SandboxClient().download_skills(uid, normalized_source, targets)
    for name, indices in requests.items():
        target = targets[name]
        try:
            if name in errors:
                raise ValueError(errors[name])
            item = prepare_skill_snapshot(target)
            if item["slug"] in seen_slugs:
                raise ValueError(f"Skill slug 重复: {item['slug']}")
        except Exception as exc:
            shutil.rmtree(target, ignore_errors=True)
            for index in indices:
                failures[index] = {"slug": name, "error": str(exc)}
            continue
        seen_slugs.add(item["slug"])
        items.append((target, item))
        for index in indices[1:]:
            failures[index] = {"slug": name, "error": f"Skill slug 重复: {item['slug']}"}
    return items, [failures[index] for index in sorted(failures)]


async def search_remote_skills(query: str, *, uid: str) -> list[dict[str, str]]:
    """按关键字搜索远程技能。"""
    query = query.strip()
    if not query:
        return []
    if query.startswith("-") or len(query) > 4096:
        raise ValueError("搜索关键字不能以短横线开头，且不能超过 4096 个字符")
    if any(ch in query for ch in ("\n", "\r", "\x00")):
        raise ValueError("搜索关键字包含非法字符")
    return await SandboxClient().search_skills(uid, query)


def _normalize_source(source: str, allowed_hosts: list[str]) -> str:
    value = str(source or "").strip()
    if not value:
        raise ValueError("source 不能为空")
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise ValueError("source 包含非法字符")

    allowed_hosts = {host.strip().lower().rstrip(".") for host in allowed_hosts}
    if len(value) > 4096:
        raise ValueError(INVALID_SOURCE_MESSAGE)
    if GITHUB_REPO_PATTERN.fullmatch(value):
        if GITHUB_HOST not in allowed_hosts or len(f"https://{GITHUB_HOST}/{value}") > 4096:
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
        or parsed.username is not None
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
    if len(value) > 255 or not is_valid_skill_slug(value):
        raise ValueError("skill 名称不合法")
    return value
