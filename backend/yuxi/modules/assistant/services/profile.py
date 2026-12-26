"""个人助理的登记、资料和设置。"""

import asyncio
import uuid

from sqlalchemy import select

from yuxi.bootstrap.capabilities import assistant_enabled
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.permissions import user_can_access_agent, user_can_manage_agent
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.runtime.agent_backends import get_agent_backend
from yuxi.modules.agents.runtime.tool_approval import ASSISTANT_TOOL_APPROVAL_MODE
from yuxi.modules.agents.services.configuration import merge_agent_config_json, prepare_agent_config_write
from yuxi.modules.agents.services.input_config import resolve_agent_run_model_spec
from yuxi.modules.agents.services.public_resources import session_work_status
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.repositories.bindings import navigation_binding
from yuxi.modules.assistant.services.configuration import (
    DEFAULT_ASSISTANT_SKILL_SELECTION,
    resolve_assistant_model_spec,
    resolve_assistant_session_skills,
)
from yuxi.modules.assistant.services.workspace import ASSISTANT_WORKDIR, ensure_assistant_workspace
from yuxi.modules.identity.models import User
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.modules.workspace.services.projects import create_project_record
from yuxi.shared.errors import InvalidInputError, PermissionDeniedError, ResourceNotFoundError


async def _navigation_fields(sessions, uid, session, agent) -> dict:
    [(_, turn, run, queued_count, unread)] = await sessions.work_facts([session], uid=uid, app_id=None)
    return {
        "name": agent.name,
        "thread_id": session.thread_id,
        "status": session_work_status(session, turn, run, queued_count),
        "unread": unread,
        "queue_paused": bool(session.queue_paused),
    }


async def assistant_navigation(db, *, user: User) -> dict:
    """导航只展示本人可见的助理名称和会话状态，不解析模型。"""
    _require_enabled()
    binding = await navigation_binding(db, user.uid)
    if binding is None:
        return {"assistant": None}
    session, agent = binding
    if not user_can_access_agent(user, agent):
        raise ResourceNotFoundError("Assistant不存在")
    return {"assistant": await _navigation_fields(SessionRepository(db), user.uid, session, agent)}


async def assistant_view(db, uid: str) -> dict:
    """读取启用功能的用户唯一绑定与当前模型可用状态。"""
    _require_enabled()
    row = await db.scalar(select(Assistant).where(Assistant.uid == uid))
    assistant = None
    session_model = configured_model = None
    if row is not None:
        sessions = SessionRepository(db)
        session = await sessions.get_session_by_thread_id(row.main_thread_id)
        user = await UserRepository(db).get_by_uid(uid)
        agent = await AgentRepository(db).get_visible_by_slug(slug=session.agent_id, user=user, for_run=False) if user else None
        if agent is None or agent.id != row.agent_id:
            raise ResourceNotFoundError("Assistant不存在")
        session_model = session.config_snapshot.get("model")
        context = agent.config_json.get("context") or {}
        configured_model = context.get("model")
        assistant = {
            "id": f"assistant:{uid}",
            "agent_id": agent.slug,
            **await _navigation_fields(sessions, uid, session, agent),
            "icon": agent.to_dict()["icon"],
            "system_prompt": context.get("system_prompt", ""),
            "can_manage": user_can_manage_agent(user, agent),
            "project_id": row.project_id,
        }
    error = None
    try:
        await resolve_assistant_model_spec(session_model=session_model, configured_model=configured_model, db=db)
    except InvalidInputError as exc:
        error = "请联系管理员配置Assistant模型" if exc.code == "assistant_model_missing" else "Assistant模型不可用"
    return {"assistant": assistant, "model_available": error is None, "model_error": error}


async def require_assistant_main_session(db, *, uid: str, thread_id: str) -> None:
    """只允许操作当前用户登记的助理主会话。"""
    _require_enabled()
    binding = await db.get(Assistant, uid)
    if binding is None or binding.main_thread_id != thread_id:
        raise ResourceNotFoundError("助理主会话不存在")


async def assistant_settings(db, *, user: User) -> dict:
    """仅为本人助理复用普通 Agent 的配置字段及授权资源候选。"""
    _require_enabled()
    row = await db.get(Assistant, user.uid)
    agent = await db.get(Agent, row.agent_id) if row is not None else None
    if agent is None:
        raise ResourceNotFoundError("Assistant不存在")
    if not user_can_manage_agent(user, agent):
        raise PermissionDeniedError("无权读取助理设置")

    session = await SessionRepository(db).get_session_by_thread_id(row.main_thread_id)
    info = await get_agent_backend("Assistant").get_info(user_role=user.role, db=db, user=user, agent_id=agent.id)
    items = _assistant_settings_items(info["configurable_items"])
    configured = agent.config_json.get("context") or {}
    snapshot = session.config_snapshot
    context = {key: snapshot[key] for key in items if key in snapshot}
    context["model"] = snapshot.get("model") or configured.get("model", "")
    context["skills"] = resolve_assistant_session_skills(agent, snapshot)
    if "plugins" in configured and "plugins" not in snapshot:
        context["plugins"] = configured["plugins"]
    items["model"].update(description="留空使用系统设置中的助理默认模型。", placeholder="使用助理默认模型")
    items["skills"]["default"] = DEFAULT_ASSISTANT_SKILL_SELECTION
    items["plugins"]["options"] = [option for option in items["plugins"]["options"] if option["key"] != "session-cooperation"]
    items["plugins"].update(
        default=[option["key"] for option in items["plugins"]["options"]],
        description="选择助理可按需加载的插件。初始跟随部署目录，保存选择后按所选插件运行。",
    )
    return {"context": context, "configurable_items": items}


async def create_assistant(db, *, user, name: str, avatar: str | None) -> dict:
    """在用户锁内原子创建定义、项目、主会话与登记；重试返回既有绑定。"""
    _require_enabled()
    name = _normalize_name(name)
    if avatar is not None:
        _validate_avatar(avatar)
    _validate_assistant_profile_text(name, avatar)
    # 同一用户的创建须串行，普通项目外键的 KEY SHARE 仍可在目录锁内取得。
    operator = await db.scalar(
        select(User).where(User.uid == user.uid, User.is_deleted == 0, User.user_kind == "human").with_for_update(key_share=True)
    )
    if operator is None:
        raise ResourceNotFoundError("用户不存在")
    existing = await db.get(Assistant, operator.uid)
    if existing is not None:
        return await assistant_view(db, operator.uid)

    await asyncio.to_thread(ensure_assistant_workspace, operator.uid)
    agent = await AgentRepository(db).create(
        name=name,
        backend_id="Assistant",
        slug=f"assistant-{uuid.uuid4().hex}",
        icon=avatar,
        config_json={"context": {"system_prompt": ""}},
        created_by=operator.uid,
        creator=operator,
    )
    project = await create_project_record(
        uid=operator.uid,
        name=None,
        directory_mode="linked",
        selection_status="implicit",
        workdir_path=ASSISTANT_WORKDIR,
        db=db,
    )
    session = await SessionRepository(db).add_session(
        uid=operator.uid,
        agent_id=agent.slug,
        title=name,
        project_id=project.id,
        config_snapshot={
            "model": "",
            "system_prompt": "",
            "assistant_name": name,
            "tool_approval_mode": ASSISTANT_TOOL_APPROVAL_MODE,
        },
        metadata={"source": "assistant", "channel": "web"},
    )
    db.add(Assistant(uid=operator.uid, agent_id=agent.id, project_id=project.id, main_thread_id=session.thread_id))
    await db.commit()
    return await assistant_view(db, operator.uid)


async def update_assistant(db, *, user, updates: dict) -> dict:
    """在定义锁与主会话锁内保存配置，影响后续独立工作。"""
    _require_enabled()
    row = await db.get(Assistant, user.uid)
    if row is None:
        raise ResourceNotFoundError("Assistant不存在")
    try:
        agent, operator = await AgentRepository(db).lock_for_management(agent_id=row.agent_id, user=user)
    except PermissionError as exc:
        raise PermissionDeniedError("无权修改助理设置") from exc
    # 与协作创建保持 Agent → Session 锁序，再读取将要更新的会话配置。
    session = await SessionRepository(db).lock_session_by_thread_id(row.main_thread_id)
    if "name" in updates:
        updates["name"] = _normalize_name(updates["name"])
    if "icon" in updates:
        _validate_avatar(updates["icon"])
    _validate_assistant_profile_text(updates.get("name"), updates.get("icon"), updates.get("config_json"))
    changed_context = {}
    if updates.get("config_json") is not None:
        try:
            patch = updates["config_json"]
            schema = get_agent_backend("Assistant").context_schema
            await _validate_assistant_settings_patch(db, patch["context"], operator.role, schema)
            config, access = await prepare_agent_config_write(patch, context_schema=schema, db=db, user=operator, agent_id=agent.id)
            current_config = agent.config_json or {}
            current_context = dict(current_config.get("context") or {})
            # 输入可将连接器加入主会话，资源合并须以表单看到的现有选择为基线。
            for key in schema.get_resource_fields().keys() & config["context"].keys():
                if key in session.config_snapshot:
                    current_context[key] = session.config_snapshot[key]
            merged = merge_agent_config_json(
                {**current_config, "context": current_context}, config, resource_access=access, context_schema=schema
            )
        except ValueError as exc:
            raise InvalidInputError(str(exc), code="assistant_config_invalid") from exc
        updates["config_json"] = merged
        changed_context = {key: merged["context"][key] for key in config["context"]}
    await AgentRepository(db).update_record(agent, **updates, updated_by=operator.uid)
    if changed_context:
        session.config_snapshot = {**session.config_snapshot, **changed_context}
    _sync_assistant_profile(session, agent)
    await db.commit()
    return await assistant_view(db, operator.uid)


# 知识库固定为全部可访问范围；压缩与执行上限沿用 Schema 默认值。
_ASSISTANT_SETTINGS_HIDDEN = frozenset(
    {
        "knowledges",
        "summary_threshold",
        "summary_keep_messages",
        "summary_prompt",
        "summary_tool_result_token_limit",
        "max_execution_steps",
        "model_retry_times",
    }
)


def _assistant_settings_items(items: dict) -> dict:
    """按助理使用方式排序，并省略界面不提供的固定项。"""
    ordered = ("model", "plugins", *items)
    return {key: items[key] for key in ordered if key in items and key not in _ASSISTANT_SETTINGS_HIDDEN}


async def _validate_assistant_settings_patch(db, context: dict, role: str, schema) -> None:
    """只写入当下可编辑字段，校验可能阻断后续构图的标量。"""
    items = _assistant_settings_items(schema.get_configurable_items(user_role=role))
    for key, value in context.items():
        if key not in items:
            raise ValueError(f"助理配置项不可修改：{key}")
        item = items[key]
        if item["kind"] in {"llm", "prompt"}:
            if not isinstance(value, str) or "\x00" in value:
                raise ValueError(f"{item['name']}必须是有效文本")

    if "model" in context:
        model = context["model"].strip()
        context["model"] = await resolve_agent_run_model_spec(model, None, db) if model else ""


async def update_assistant_definition(db, agent: Agent, changes: dict) -> Agent:
    """管理页已锁定定义，按定义、主会话的顺序同步资料，事务由定义更新用例提交。"""
    _validate_assistant_profile_text(changes.get("name"), changes.get("icon"), changes.get("config_json"))
    agent = await AgentRepository(db).update_record(agent, **changes)
    if changes.get("name") is not None or changes.get("config_json") is not None:
        thread_id = await db.scalar(select(Assistant.main_thread_id).where(Assistant.agent_id == agent.id))
        if thread_id is not None:
            session = await SessionRepository(db).lock_session_by_thread_id(thread_id)
            _sync_assistant_profile(session, agent)
    return agent


def _validate_assistant_profile_text(name: str | None, icon: str | None, config_json: dict | None = None) -> None:
    """在两个写入口按持久列宽核对资料，名称按实际保存的去空白值计数。"""
    if name is not None and len(name.strip()) > Agent.name.type.length:
        raise InvalidInputError(f"名称长度必须为 1 至 {Agent.name.type.length}", code="assistant_name_length")
    if icon is not None and len(icon) > Agent.icon.type.length:
        raise InvalidInputError(f"头像长度不能超过 {Agent.icon.type.length}")
    prompt = ((config_json or {}).get("context") or {}).get("system_prompt")
    if any(isinstance(value, str) and "\x00" in value for value in (name, icon, prompt)):
        raise InvalidInputError("助理资料不能包含空字符（U+0000）")


def _sync_assistant_profile(session, agent: Agent) -> None:
    """更新已锁定主会话的资料，仅影响后续新输入。"""
    session.config_snapshot = {
        **session.config_snapshot,
        "assistant_name": agent.name,
        "system_prompt": (agent.config_json.get("context") or {}).get("system_prompt", ""),
    }


async def assistant_task_summary(db, *, uid: str, active_only: bool = False) -> dict:
    """查询本人助理直属委派根的整棵树，状态复用普通协作摘要。"""
    from yuxi.modules.agents.services.cooperation import tree_snapshot

    _require_enabled()
    registration = await db.get(Assistant, uid)
    if registration is None:
        raise ResourceNotFoundError("Assistant不存在")
    caller = await SessionRepository(db).get_session_by_thread_id(registration.main_thread_id)
    return await tree_snapshot(db, caller, delegated=True, active_only=active_only)


def _normalize_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise InvalidInputError("名称不能为空", code="assistant_name_length")
    return name.strip()


def _validate_avatar(avatar: str | None) -> None:
    if not isinstance(avatar, str) or not avatar.strip():
        raise InvalidInputError("头像必须为非空字符串")


def _require_enabled() -> None:
    if not assistant_enabled():
        raise ResourceNotFoundError("Assistant功能未启用")
