"""Web 消息的可信来源与会话导航信息。"""

from collections.abc import Iterable

from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.runtime.agent_backends import AgentBackendNotFoundError, get_agent_backend
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.thread_access import require_thread


def _navigation_target(member: Session) -> dict:
    """来源身份与根页面分别表达，成员在根页面侧栏打开。"""
    return {
        "session_id": member.thread_id,
        "tree_root_session_id": member.tree_root_thread_id,
        "parent_session_id": member.parent_thread_id,
        "name": member.title or ("协作会话" if member.parent_thread_id else "主会话"),
    }


async def navigation_targets(db, *, scope: ActorScope, members: Iterable[Session], identify_main: bool = False) -> dict[str, dict]:
    """同一授权范围内，只有登记主会话用当前助理名称，其他会话保留各自标题。"""
    members = list(members)
    targets = {member.thread_id: _navigation_target(member) for member in members}
    main_id = None
    if scope.app_id is None:
        for member in members:
            if member.parent_thread_id:
                continue
            agent = await AgentRepository(db).get_by_slug(member.agent_id)
            if agent is None:
                continue
            try:
                backend = get_agent_backend(agent.backend_id)
            except AgentBackendNotFoundError:
                continue
            title = await backend.navigation_title(db=db, agent_item=agent, member=member)
            if title is not None:
                main_id = member.thread_id
                targets[main_id]["name"] = title
                break
    # 只有 Web 直达链接需要选择阅读协议。公开协作摘要和来源卡片沿用原有字段。
    if identify_main:
        for session_id, target in targets.items():
            target["is_assistant_main"] = session_id == main_id
    return targets


async def get_session_navigation(*, db, scope: ActorScope, thread_id: str) -> dict:
    """按完整用户与 APP 作用域解析目标页面。"""
    member = await require_thread(db=db, scope=scope, thread_id=thread_id)
    targets = await navigation_targets(db, scope=scope, members=[member], identify_main=True)
    return targets[thread_id]


async def get_input_origins(*, db, scope: ActorScope, thread_id: str, input_ids: list[str]) -> dict:
    """从持久 Input 读取可信来源，精确来源事实补充事件标题与正文。"""
    await require_thread(db=db, scope=scope, thread_id=thread_id)
    rows = await AgentInputRepository(db).origins(thread_id=thread_id, uid=scope.uid, app_id=scope.app_id, input_ids=input_ids)
    targets = await navigation_targets(db, scope=scope, members=(row.Session for row in rows if row.Session is not None))
    origins = {}
    for input_id, source, api_key_id, source_run_id, member, inbox_title, inbox_content, reason, instruction in rows:
        if source == "cooperation":
            target = targets.get(member.thread_id) if member else None
            origins[input_id] = {
                "kind": "session",
                "label": target["name"] if target else "协作会话",
                "target": {**target, "run_id": source_run_id} if target else None,
            }
        elif source == "assistant_wakeup":
            origins[input_id] = {"kind": "wakeup"}
            if reason is not None:
                origins[input_id].update(title=reason, content=instruction)
        elif source == "assistant_channel":
            origins[input_id] = {"kind": "channel", "label": "消息渠道", "target": None}
        elif source == "assistant_inbox":
            origins[input_id] = {"kind": "inbox"}
            if inbox_title is not None:
                origins[input_id].update(title=inbox_title, content=inbox_content)
        elif source == "scheduled_agent":
            origins[input_id] = {"kind": "schedule", "label": "定时任务", "target": None}
        elif api_key_id is not None:
            origins[input_id] = {"kind": "api", "label": "API 事件", "target": None}
        elif source not in {"chat", "public_api"}:
            origins[input_id] = {"kind": "system", "label": "系统事件", "target": None}
    return {"origins": origins}
