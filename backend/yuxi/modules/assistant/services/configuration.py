"""个人助理的模型、资源选择与执行快照。"""

from copy import deepcopy

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.runtime.context import ResourceSelection
from yuxi.modules.agents.runtime.tool_approval import ASSISTANT_TOOL_APPROVAL_MODE
from yuxi.modules.agents.services.input_config import (
    merge_mcp_selections,
    resolve_agent_run_model_spec,
    resolve_agent_run_tool_approval_mode,
)
from yuxi.modules.extensions.plugins import registry
from yuxi.modules.system.options import system_options
from yuxi.shared.errors import InvalidInputError

DEFAULT_ASSISTANT_SKILL_SELECTION = "all"


async def initial_assistant_snapshot(db, agent, snapshot: dict, requested_model: str | None) -> dict:
    """创建会话时保留默认插件的动态选择，新工作按当时的部署目录解析。"""
    configured = (agent.config_json or {}).get("context") or {}
    snapshot["assistant_name"] = agent.name
    snapshot["model"] = await resolve_assistant_model_spec(requested_model=requested_model, configured_model=snapshot.get("model"), db=db)
    if "skills" not in configured:
        snapshot["skills"] = DEFAULT_ASSISTANT_SKILL_SELECTION
    if "plugins" not in configured:
        snapshot.pop("plugins", None)
    snapshot["knowledges"] = "all"
    snapshot["tool_approval_mode"] = ASSISTANT_TOOL_APPROVAL_MODE
    return snapshot


async def assistant_input_config(db, agent, session, *, current, model_spec, tool_approval_mode, mcps) -> dict:
    """接收新工作时重新解析当前选择。引导只接收本次明确附带的连接器，沿用被接管的 Run 配置。"""
    if current is not None:
        snapshot = deepcopy(current.input_payload["context_snapshot"])
        if mcps:
            snapshot["mcps"] = merge_mcp_selections(snapshot.get("mcps", []), mcps)
    else:
        snapshot = deepcopy(session.config_snapshot)
        configured = (agent.config_json or {}).get("context") or {}
        snapshot["assistant_name"] = agent.name
        selected = snapshot.get("model")
        snapshot["model"] = await resolve_assistant_model_spec(
            requested_model=model_spec, session_model=selected, configured_model=configured.get("model"), db=db
        )
        # 旧会话的首次选择需要保存。显式清空后继续跟随系统设置。
        if model_spec is None and not (selected or "").strip() and "model" not in configured:
            session.config_snapshot = deepcopy(snapshot)
        snapshot.update(assistant_resources(agent, snapshot))
        if tool_approval_mode is not None:
            resolve_agent_run_tool_approval_mode(tool_approval_mode)
    snapshot["tool_approval_mode"] = ASSISTANT_TOOL_APPROVAL_MODE
    return {"context_snapshot": snapshot, "submitted_mcps": mcps or []}


def assistant_resources(agent, snapshot: dict) -> dict:
    """资源候选和实际新输入使用相同的选择优先级，访问授权留给各自的读取入口。"""
    return {
        "plugins": _session_plugins(agent, snapshot),
        "skills": resolve_assistant_session_skills(agent, snapshot),
        "knowledges": "all",
    }


def resolve_assistant_session_skills(agent_item, session_config: dict) -> ResourceSelection:
    """按会话和定义解析新任务的 Skill 选择，缺省使用全部可访问的常规 Skill。"""
    configured = (agent_item.config_json or {}).get("context") or {}
    return session_config.get("skills", configured.get("skills", DEFAULT_ASSISTANT_SKILL_SELECTION))


def _session_plugins(agent_item, session_config: dict) -> list[str]:
    """为新的助理工作及其输入候选解析会话、定义或部署目录中的插件选择。"""
    if "plugins" in session_config:
        return session_config["plugins"]
    configured = (agent_item.config_json or {}).get("context") or {}
    if "plugins" in configured:
        return configured["plugins"]
    return [plugin.plugin_id for plugin in registry.get_deployment_enabled_plugins() if plugin.plugin_id != "session-cooperation"]


async def resolve_assistant_model_spec(
    *,
    requested_model: str | None = None,
    session_model: str | None = None,
    configured_model: str | None = None,
    db: AsyncSession | None = None,
) -> str:
    """助理按显式输入、会话、定义和专用默认值解析模型，复用聊天模型校验。"""
    if requested_model is not None:
        return await resolve_agent_run_model_spec(requested_model, None, db)
    model = next(
        (candidate.strip() for candidate in (session_model, configured_model) if isinstance(candidate, str) and candidate.strip()),
        None,
    )
    if model is None:
        model = str((await system_options.get(db))["assistant_model"] or "").strip()
    if not model:
        raise InvalidInputError("请联系管理员配置Assistant模型", code="assistant_model_missing")
    return await resolve_agent_run_model_spec(None, model, db)
