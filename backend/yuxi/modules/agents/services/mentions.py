from __future__ import annotations

import asyncio

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.runtime.agent_backends import AgentBackendNotFoundError, get_agent_backend
from yuxi.modules.agents.runtime.context import parse_resource_selection, resolve_agent_resource_options
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.thread_access import require_thread
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import validate_thread_id
from yuxi.modules.workspace.runtime_paths import runtime_path_for_workdir_scope, runtime_workspace_path
from yuxi.modules.workspace.services.bindings import resolve_authorized_workdir
from yuxi.shared.datetime import format_utc_datetime
from yuxi.shared.errors import ResourceNotFoundError

MENTION_EXCLUDE_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".idea",
        ".vscode",
        "dist",
        "build",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)
MAX_MENTION_RESULTS = 50
MAX_MENTION_CANDIDATES = 500
KNOWLEDGE_MENTION_TIMEOUT_SECONDS = 2


async def list_session_mention_resources(*, db, scope: ActorScope, thread_id: str, user) -> dict[str, list[dict[str, str]]]:
    """使用请求的只读会话校验归属，按会话快照列出可访问候选。"""
    agent_session = await require_thread(db=db, scope=scope, thread_id=thread_id)
    agent = await AgentRepository(db).get_visible_by_slug(slug=agent_session.agent_id, user=user, for_run=True)
    if agent is None:
        raise ResourceNotFoundError("智能体不存在或无权限访问")
    if agent_session.config_snapshot is None:
        raise ValueError("Session 缺少配置快照")

    try:
        backend = get_agent_backend(agent.backend_id)
    except AgentBackendNotFoundError as exc:
        raise ResourceNotFoundError(str(exc)) from exc
    defaults = backend.context_schema()
    config = agent_session.config_snapshot
    config = backend.prepare_resource_config(agent_item=agent, config=config)
    selections = {
        field: parse_resource_selection(field, config.get(field, getattr(defaults, field))) for field in ("plugins", "skills", "knowledges")
    }
    fields_to_load = {field for field, selection in selections.items() if selection}
    options = await resolve_agent_resource_options(fields_to_load - {"knowledges"}, db=db, user=user, agent_id=agent.id)
    if "knowledges" in fields_to_load:
        from yuxi.modules.knowledge.mcp.client import knowledge_resource_options

        # Knowledge MCP 也需要从同一个连接池取连接。
        await db.close()
        try:
            async with asyncio.timeout(KNOWLEDGE_MENTION_TIMEOUT_SECONDS):
                options["knowledges"] = await knowledge_resource_options(scope.uid)
        except TimeoutError:
            logger.bind(component="session_mentions", resource="knowledges", error_type="TimeoutError", available=False).warning(
                "会话知识库候选加载超时"
            )

    resources = {}
    for field, selection in selections.items():
        candidates = options.get(field, [])
        if selection != "all":
            selected_keys = set(selection)
            candidates = [option for option in candidates if option["key"] in selected_keys]
        resources[field] = candidates
    return resources


async def search_session_mentions(*, db, scope: ActorScope, query: str) -> list[dict]:
    """仅按标题列出当前用户与 APP 可见的最近对话。"""
    rows, _ = await SessionRepository(db).search_sessions(uid=scope.uid, app_id=scope.app_id, query=query, limit=10, title_only=True)
    return [
        {
            "thread_id": row["agent_session"].thread_id,
            "title": row["agent_session"].title,
            "updated_at": format_utc_datetime(row["agent_session"].updated_at),
        }
        for row in rows
    ]


class MentionThreadNotFoundError(LookupError):
    """当前用户不可见指定 mention thread。"""


class InvalidMentionThreadError(ValueError):
    """mention thread id 不满足运行时 identity 约束。"""


def _rank_entries(entries: list[dict], query: str, source: str) -> list[dict]:
    query_lower = query.lower()
    name_matches = []
    path_matches = []
    for entry in entries:
        name = str(entry["name"])
        path = str(entry["path"])
        name_lower = name.lower()
        path_lower = path.lower()
        if query_lower in name_lower:
            if name_lower == query_lower:
                score = 1000.0
            else:
                score = 500.0
                if name_lower.startswith(query_lower):
                    score += 50.0
                if name_lower.endswith(query_lower):
                    score += 20.0
                score -= min(max(name_lower.find(query_lower), 0), 30.0)
                score -= min(len(name) * 0.5, 50.0)
            name_matches.append((score, entry))
        elif query_lower in path_lower:
            path_matches.append((len(path), entry))

    name_matches.sort(key=lambda item: -item[0])
    path_matches.sort(key=lambda item: item[0])
    ranked = [entry for _score, entry in name_matches] + [entry for _length, entry in path_matches]
    return [
        {
            "name": str(entry["name"]),
            "path": f"{entry['path']}/" if entry["is_dir"] else str(entry["path"]),
            "is_dir": bool(entry["is_dir"]),
            "source": source,
        }
        for entry in ranked
    ]


def _runtime_entry(entry: dict, runtime_path: str) -> dict:
    """把搜索结果转换为可直接写入 Agent mention 的 runtime 路径。"""
    path = f"{runtime_path}/" if entry["is_dir"] else runtime_path
    return {**entry, "path": path}


async def _search_workspace(uid: str, query: str) -> list[dict]:
    try:
        entries = await asyncio.to_thread(
            Workspace(uid).search_authorized_tree,
            "/",
            query,
            exclude_directories=MENTION_EXCLUDE_DIRS,
            exclude_hidden=True,
            max_results=MAX_MENTION_CANDIDATES,
        )
    except FileNotFoundError:
        return []
    ranked = _rank_entries(entries, query, "workspace")
    return [_runtime_entry(entry, runtime_workspace_path(str(entry["path"]))) for entry in ranked]


async def _search_workdir(workdir, query: str) -> list[dict]:
    try:
        entries = await asyncio.to_thread(
            workdir.search,
            query,
            exclude_directories=MENTION_EXCLUDE_DIRS,
            exclude_hidden=True,
            max_results=MAX_MENTION_CANDIDATES,
        )
    except FileNotFoundError:
        return []
    ranked = _rank_entries(entries, query, "thread")
    return [
        _runtime_entry(
            entry,
            runtime_path_for_workdir_scope(workdir.relative_path, str(entry["path"])),
        )
        for entry in ranked
    ]


async def search_mentions(
    *,
    thread_id: str | None,
    query: str,
    sources: str | None,
    current_user,
    db,
) -> list[dict]:
    """用同一个有界实时扫描搜索当前 Workdir 与 UserWorkspace。"""
    normalized_query = str(query or "").strip()
    if not normalized_query:
        return []

    uid = str(current_user.uid)
    effective_thread_id: str | None = None
    if thread_id:
        agent_session = await SessionRepository(db).get_session_by_thread_id(thread_id)
        if agent_session:
            if agent_session.uid != uid or agent_session.status == "deleted":
                raise MentionThreadNotFoundError("对话线程不存在")
            effective_thread_id = thread_id
        else:
            try:
                validate_thread_id(thread_id)
            except ValueError as exc:
                raise InvalidMentionThreadError("非法的 thread_id 格式") from exc

    source_list = [item.strip().lower() for item in sources.split(",")] if sources else None
    selected_sources = source_list or (["thread", "workspace"] if effective_thread_id else ["workspace"])
    results: list[dict] = []
    if "thread" in selected_sources and effective_thread_id:
        access = await resolve_authorized_workdir(thread_id=effective_thread_id, uid=uid, db=db)
        results.extend(await _search_workdir(access.workdir, normalized_query))
    if "workspace" in selected_sources and len(results) < MAX_MENTION_RESULTS:
        results.extend(await _search_workspace(uid, normalized_query))
    return results[:MAX_MENTION_RESULTS]
