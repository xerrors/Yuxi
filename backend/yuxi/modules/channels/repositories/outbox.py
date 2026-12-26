"""渠道出站队列的通用持久化操作。"""

from __future__ import annotations

import uuid

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from yuxi.modules.channels.models import ChannelDelivery, ChannelReply

UNBOUND = "消息渠道已解绑或尚未配对，请在消息渠道设置中检查"
__all__ = ["UNBOUND", "enqueue_reply", "get_delivery", "pending_reply", "withdraw_pending"]


async def enqueue_reply(db, binding_id, message_id, key, body, *, delivery_message_id=None):
    """按渠道绑定登记幂等出站消息。"""
    await db.execute(
        insert(ChannelReply)
        .values(
            binding_id=binding_id,
            message_id=message_id,
            dedup_key=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            delivery_message_id=delivery_message_id,
            body=body,
        )
        .on_conflict_do_nothing(index_elements=[ChannelReply.dedup_key])
    )


async def get_delivery(db, message_id: int | None) -> ChannelDelivery | None:
    """按正式消息读取最新渠道交付记录。"""
    if message_id is None:
        return None
    return await db.get(ChannelDelivery, message_id, populate_existing=True)


async def pending_reply(db, binding_id):
    """严格保留同一绑定的出站顺序。"""
    return await db.scalar(
        select(ChannelReply)
        .where(ChannelReply.binding_id == binding_id, ChannelReply.due_at.is_not(None))
        .order_by(ChannelReply.id)
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def withdraw_pending(db, binding_id: str) -> None:
    """解绑时撤回该绑定的全部未发交付。"""
    pending = select(ChannelDelivery.message_id).where(ChannelDelivery.status.in_(("queued", "retrying")))
    withdrawn = await db.scalars(
        update(ChannelReply)
        .where(ChannelReply.binding_id == binding_id, ChannelReply.due_at.is_not(None), ChannelReply.delivery_message_id.in_(pending))
        .values(due_at=None, body=None)
        .returning(ChannelReply.delivery_message_id)
    )
    if ids := list(withdrawn):
        await db.execute(
            update(ChannelDelivery)
            .where(ChannelDelivery.message_id.in_(ids), ChannelDelivery.status.in_(("queued", "retrying")))
            .values(status="failed", error=UNBOUND)
        )
