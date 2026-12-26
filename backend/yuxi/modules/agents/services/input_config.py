"""通用执行配置的解析、校验和输入快照。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import fields

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.runtime.context import ResourceSelection, validate_resource_selection
from yuxi.modules.agents.runtime.tool_approval import (
    DEFAULT_TOOL_APPROVAL_MODE,
    normalize_tool_approval_mode,
)
from yuxi.modules.models.providers.cache import model_cache
from yuxi.modules.system.options import system_options
from yuxi.shared.errors import InvalidInputError


def configured_agent_context(agent_item, agent_backend):
    """结合后端默认值与智能体已保存的配置。"""
    context = agent_backend.context_schema()
    context.update_config((agent_item.config_json or {}).get("context") or {})
    return context


async def resolve_agent_run_model_spec(requested_model: str | None, configured_model: str | None, db: AsyncSession | None = None) -> str:
    """按显式值、Agent 配置和系统默认值选择聊天模型。"""
    if requested_model is not None and not requested_model.strip():
        raise InvalidInputError("显式模型标识不能为空")
    model_spec = next(
        (candidate.strip() for candidate in (requested_model, configured_model) if isinstance(candidate, str) and candidate.strip()),
        None,
    )
    if model_spec is None:
        model_spec = str((await system_options.get(db))["default_model"]).strip()
    info = model_cache.get_model_info(model_spec)
    if not info or info.model_type != "chat":
        raise InvalidInputError(f"未找到可用聊天模型: '{model_spec}'", code="chat_model_not_found")
    return model_spec


def resolve_agent_run_tool_approval_mode(requested_mode: str | None) -> str:
    """解析会话或单次输入选择的审批模式，省略时使用默认审批。"""
    source = requested_mode if requested_mode is not None else DEFAULT_TOOL_APPROVAL_MODE
    try:
        return normalize_tool_approval_mode(source)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc


def merge_mcp_selections(*selections: ResourceSelection) -> ResourceSelection:
    """合并会话连接器选择，保序去重并保留 all 的动态语义。"""
    try:
        selections = [validate_resource_selection("mcps", selection) for selection in selections]
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc
    merged = []
    for selection in selections:
        if selection == "all":
            return "all"
        merged.extend(selection)
    return list(dict.fromkeys(merged))


async def resolve_agent_context_snapshot(
    model_spec: str | None,
    tool_approval_mode: str | None,
    agent_item,
    agent_backend,
    db: AsyncSession | None = None,
) -> dict:
    """保存 Agent 配置值与 Schema 默认值，保留资源选择而不固化授权结果。"""
    context = configured_agent_context(agent_item, agent_backend)
    snapshot = {item.name: deepcopy(getattr(context, item.name)) for item in fields(context) if item.metadata.get("configurable", True)}
    snapshot["model"] = await resolve_agent_run_model_spec(model_spec, context.model, db)
    snapshot["tool_approval_mode"] = resolve_agent_run_tool_approval_mode(tool_approval_mode)
    return snapshot


async def prepare_standard_input_payload(
    *,
    db: AsyncSession,
    agent_item,
    agent_backend,
    agent_session,
    current,
    source: str,
    event_type: str,
    model_spec: str | None,
    tool_approval_mode: str | None,
    mcps: list[str] | None,
) -> dict:
    """为普通 Agent 准备一次输入的上下文快照。"""
    if current is not None:
        snapshot = deepcopy(current.input_payload["context_snapshot"])
        if "mcps" in agent_session.config_snapshot:
            snapshot["mcps"] = merge_mcp_selections(snapshot.get("mcps", []), agent_session.config_snapshot["mcps"])
    else:
        snapshot = deepcopy(agent_session.config_snapshot)
        if model_spec is not None:
            snapshot["model"] = await resolve_agent_run_model_spec(model_spec, None, db)
        elif source == "scheduled_agent" and event_type == "agent.session.input.message":
            snapshot["model"] = await resolve_agent_run_model_spec(None, configured_agent_context(agent_item, agent_backend).model, db)
        if tool_approval_mode is not None:
            snapshot["tool_approval_mode"] = resolve_agent_run_tool_approval_mode(tool_approval_mode)
    return {"context_snapshot": snapshot, "submitted_mcps": mcps or []}
