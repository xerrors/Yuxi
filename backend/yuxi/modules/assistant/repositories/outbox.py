"""渠道来源从已持久化的 Input、来信与预约继承。"""

from sqlalchemy import select

from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.agents.models.inbox import AgentInbox
from yuxi.modules.agents.models.wakeups import SessionWakeup
from yuxi.modules.assistant.repositories.channel_bindings import paired_binding
from yuxi.modules.channels.models import ChannelBinding, ChannelRoute, ChannelWakeup
from yuxi.shared.errors import StateConflictError

WAKEUP_DELIVERY_KEY = "delivery"
__all__ = [
    "WAKEUP_DELIVERY_KEY",
    "resolve_channel",
    "assistant_main_thread",
    "reply_route",
    "wakeup_delivery",
    "inherit_wakeup_route",
]


async def resolve_channel(db, row: AgentInbox) -> ChannelBinding | None:
    """普通收件没有路由。已撤销的来信禁止降级后继续投递。"""
    route = await db.get(ChannelRoute, row.id)
    if route is None:
        return None
    binding = await paired_binding(db, row.uid, row.source, binding_id=route.binding_id) if route.binding_id else None
    if binding is None:
        raise StateConflictError("消息渠道已解绑")
    return binding


async def assistant_main_thread(db, run) -> str | None:
    """核对执行者是当前用户登记的助理，同名的普通工具不使用助理发件协议。"""
    return await db.scalar(
        select(Assistant.main_thread_id)
        .join(Agent, Agent.id == Assistant.agent_id)
        .where(Assistant.uid == run.uid, Agent.slug == run.agent_slug)
    )


async def reply_route(db, run, origin):
    """只按本人当前会话和可信来信主键查原回复地址。"""
    if run.app_id is not None or origin.source not in {"assistant_channel", "assistant_wakeup"}:
        return None, None
    query = select(ChannelRoute, AgentInbox.source).join(AgentInbox).where(AgentInbox.uid == run.uid, AgentInbox.thread_id == run.thread_id)
    if origin.source == "assistant_channel":
        query = query.where(ChannelRoute.inbox_id == origin.external_id, AgentInbox.source == origin.channel)
    else:
        query = query.join(ChannelWakeup, ChannelWakeup.inbox_id == ChannelRoute.inbox_id).where(
            ChannelWakeup.wakeup_id == origin.external_id
        )
    return (await db.execute(query)).one_or_none() or (None, None)


async def wakeup_delivery(db, run) -> dict | None:
    """回读本人原预约冻结的交付授权。"""
    condition = await db.scalar(
        select(SessionWakeup.condition_data).where(
            SessionWakeup.id == run.external_id,
            SessionWakeup.uid == run.uid,
            SessionWakeup.thread_id == run.thread_id,
            SessionWakeup.app_id.is_(None),
        )
    )
    return condition.get(WAKEUP_DELIVERY_KEY) if isinstance(condition, dict) else None


async def inherit_wakeup_route(db, source_wakeup_id, target_wakeup_id):
    """后继预约保留同一来信的来源，即使连接随后被撤销。"""
    source = await db.get(ChannelWakeup, source_wakeup_id)
    if source is not None:
        await db.flush()
        db.add(ChannelWakeup(wakeup_id=target_wakeup_id, inbox_id=source.inbox_id))
