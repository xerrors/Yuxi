"""个人助理登记与主会话查询。"""

from sqlalchemy import select
from sqlalchemy.orm import defer, load_only

from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.permissions import user_can_access_agent
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.identity.models import User


def assistant_definition(uid):
    """按登记用户筛选助理定义，不要求其主会话当前可用。"""
    return select(Agent).join(Assistant, Assistant.agent_id == Agent.id).where(Assistant.uid == uid)


async def assistant_identity(db, user: User) -> tuple[str | None, str | None]:
    """保留本人助理的登记身份，定义转移且不可见时隐藏新名称。"""
    agent = await db.scalar(
        assistant_definition(user.uid).options(
            load_only(Agent.slug, Agent.name, Agent.visibility, Agent.created_by, Agent.is_builtin, Agent.share_config)
        )
    )
    if agent is None:
        return None, None
    return agent.slug, agent.name if user_can_access_agent(user, agent) else None


def registered_assistant_session():
    """工具授权须核对当前会话的完整登记，不能只匹配线程编号。"""
    return (
        assistant_definition(Session.uid)
        .with_only_columns(Assistant.uid)
        .where(Assistant.main_thread_id == Session.thread_id, Assistant.project_id == Session.project_id, Agent.slug == Session.agent_id)
        .correlate(Session)
        .exists()
    )


async def navigation_binding(db, uid: str) -> tuple[Session, Agent] | None:
    """只读取本人登记的主会话与定义，排除会话快照和助理运行配置。"""
    statement = (
        select(Session, Agent)
        .select_from(Assistant)
        .join(Session, Session.thread_id == Assistant.main_thread_id)
        .join(Agent, Agent.id == Assistant.agent_id)
        .where(
            Assistant.uid == uid,
            Session.uid == uid,
            Session.app_id.is_(None),
            Session.status != "deleted",
            Session.agent_id == Agent.slug,
        )
        .options(load_only(Session.thread_id, Session.queue_paused, Session.last_viewed_run_id), defer(Agent.config_json))
    )
    return (await db.execute(statement)).tuples().one_or_none()


async def is_assistant(db, agent_slug: str) -> bool:
    """判断智能体是否已登记为助理。"""
    return await db.scalar(select(registered_assistant_agent(agent_slug)))


async def is_assistant_main_thread(db, thread_id: str) -> bool:
    """判断会话是否为助理主会话。"""
    return await db.scalar(select(registered_assistant_main_thread(thread_id)))


def registered_assistant_agent(agent_slug):
    """按登记的 Agent 身份筛选使用助理交付协议的会话。"""
    return select(Assistant.uid).join(Agent, Agent.id == Assistant.agent_id).where(Agent.slug == agent_slug).exists()


def registered_assistant_main_thread(thread_id):
    """匹配登记的主会话，可用树根 ID 判断整个主会话树。"""
    return select(Assistant.uid).where(Assistant.main_thread_id == thread_id).exists()
