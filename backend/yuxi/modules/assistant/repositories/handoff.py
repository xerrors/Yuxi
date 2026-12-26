"""交接引用的权限和来源验证，限定到同一主体、会话与实际消费的输入。"""

from sqlalchemy import select

from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.input import cooperation_dispatch_condition
from yuxi.modules.agents.repositories.messages import MESSAGE_SEARCH_EXCLUDED_TYPES
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.repositories.bindings import registered_assistant_agent
from yuxi.shared.errors import InvalidInputError


async def delegated_target_matches(db, run: AgentRun, target: Session, prior_input_id: str | None) -> bool:
    """要求独立根由本主会话直接创建，接续时还须验证原委派输入。"""
    if (
        run.app_id is not None
        or target.uid != run.uid
        or target.app_id is not None
        or target.parent_thread_id
        or target.tree_root_thread_id != target.thread_id
        or target.thread_id == run.thread_id
    ):
        return False
    origin = (
        select(AgentRun.id)
        .join(Assistant, Assistant.main_thread_id == AgentRun.thread_id)
        .where(
            Assistant.uid == run.uid,
            AgentRun.id == target.created_by_run_id,
            AgentRun.thread_id == run.thread_id,
            AgentRun.uid == run.uid,
            AgentRun.app_id.is_(None),
            ~registered_assistant_agent(target.agent_id),
        )
    )
    if not await db.scalar(origin.exists().select()):
        return False
    if prior_input_id is None:
        return True
    prior = (
        select(AgentInput.id)
        .join(AgentRun, cooperation_dispatch_condition(AgentRun))
        .where(
            AgentInput.id == prior_input_id,
            AgentInput.thread_id == target.thread_id,
            AgentInput.uid == run.uid,
            AgentInput.app_id.is_(None),
            AgentRun.uid == run.uid,
            AgentRun.thread_id == run.thread_id,
            AgentRun.app_id.is_(None),
        )
    )
    return bool(await db.scalar(prior.exists().select()))


async def handoff_quotes(db, run: AgentRun, ids: list[int], *, current: bool) -> list[dict]:
    """仅摘取已消费的本人文字，拒绝后台消息、不可见事件和缺失的引用。"""
    statement = (
        select(Message.id, Message.content, Message.created_at)
        .join(AgentInput, AgentInput.id == Message.source_input_id)
        .where(
            AgentInput.uid == run.uid,
            AgentInput.thread_id == run.thread_id,
            AgentInput.app_id.is_(None),
            AgentInput.source.in_(DIRECT_INPUT_SOURCES),
            AgentInput.status == "consumed",
            Message.session_record_id == run.session_record_id,
            Message.turn_id == AgentInput.turn_id,
            Message.role == "user",
            Message.message_type.not_in((*MESSAGE_SEARCH_EXCLUDED_TYPES, "resume", "tool_call")),
            Message.delivery_status.in_(("dispatched", "complete")),
        )
    )
    rows = []
    if ids:
        rows = (await db.execute(statement.where(Message.id.in_(ids)).order_by(Message.id))).all()
        if len(rows) != len(set(ids)):
            raise InvalidInputError("交接的用户原话不在本主会话可见范围内，请重新核对")
    latest = None
    if current:
        latest = (
            await db.execute(
                statement.where(AgentInput.turn_id == run.turn_id).order_by(AgentInput.received_seq.desc(), Message.id.desc()).limit(1)
            )
        ).first()
        if latest is None:
            raise InvalidInputError("本轮没有可交接的用户原话")
        if latest.id not in ids:
            rows.append(latest)
    if any(not row.content.strip() or len(row.content) > 3000 for row in rows):
        raise InvalidInputError("原话为空或超过 3000 字，请只转述与任务有关的要求")
    return [
        {"message_id": row.id, "at": row.created_at.isoformat(), "text": row.content, "current": latest is not None and row.id == latest.id}
        for row in rows
    ]
