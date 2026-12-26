"""本人渠道绑定、一次性配对码与长连接租约的持久化。"""

from sqlalchemy import or_, select, update

from yuxi.modules.channels.models import ChannelBinding, ChannelPairing
from yuxi.modules.identity.models import User
from yuxi.shared.datetime import utc_now


async def lock_binding(db, uid, provider, *, binding_id=None):
    """按本人和渠道锁住当前绑定，可限定原始绑定防止换绑后误撤。"""
    query = select(ChannelBinding).where(ChannelBinding.uid == uid, ChannelBinding.provider == provider)
    if binding_id is not None:
        query = query.where(ChannelBinding.id == binding_id)
    return await db.scalar(query.with_for_update().execution_options(populate_existing=True))


def _paired(uid):
    return (
        ChannelBinding.uid == uid,
        ChannelBinding.peer.is_not(None),
        ChannelBinding.conversation.is_not(None),
    )


async def paired_binding(db, uid, provider, *, binding_id=None):
    """在登记投递的事务内持有有效本人绑定的共享锁。"""
    query = select(ChannelBinding).where(*_paired(uid), ChannelBinding.provider == provider)
    if binding_id is not None:
        query = query.where(ChannelBinding.id == binding_id)
    return await db.scalar(query.with_for_update(read=True))


async def paired_providers(db, uid):
    """提供当前用户已完成私聊配对的渠道名。"""
    return await db.scalars(select(ChannelBinding.provider).where(*_paired(uid)))


async def list_bindings(db, uid):
    """查询此用户的所有渠道连接及状态。"""
    return await db.scalars(select(ChannelBinding).where(ChannelBinding.uid == uid))


async def revoke_pairings(db, binding_id):
    """撤销尚可用的配对码，保留已使用的请求 ID。"""
    await db.execute(
        update(ChannelPairing)
        .where(ChannelPairing.binding_id == binding_id, ChannelPairing.encrypted_code.is_not(None))
        .values(encrypted_code=None)
    )


async def active_pairing(db, binding_id):
    """只读取本绑定尚未撤销或过期的配对请求。"""
    return await db.scalar(
        select(ChannelPairing).where(
            ChannelPairing.binding_id == binding_id, ChannelPairing.encrypted_code.is_not(None), ChannelPairing.expires_at > utc_now()
        )
    )


async def active_leases(db):
    """监督循环只读取尚未删除用户的租约状态。"""
    rows = await db.execute(select(ChannelBinding.id, ChannelBinding.lease_until).join(User).where(User.is_deleted == 0))
    return dict(rows.all())


async def claim_binding(db, binding_id, owner, lease):
    """条件更新保证同一时刻只有一个有效的连接持有者。"""
    now = utc_now()
    return await db.scalar(
        update(ChannelBinding)
        .where(ChannelBinding.id == binding_id, or_(ChannelBinding.lease_until.is_(None), ChannelBinding.lease_until <= now))
        .values(lease_owner=owner, lease_until=now + lease, status="connecting")
        .returning(ChannelBinding)
    )


def _owned(binding_id, owner):
    return (ChannelBinding.id == binding_id, ChannelBinding.lease_owner == owner, ChannelBinding.lease_until > utc_now())


async def lock_owned_binding(db, binding_id, owner):
    """收发都必须持绑定锁，排队等待取得锁时租约也可能已过期。"""
    query = select(ChannelBinding).where(*_owned(binding_id, owner)).with_for_update().execution_options(populate_existing=True)
    binding = await db.scalar(query)
    return binding if binding is not None and binding.lease_until > utc_now() else None


async def update_owned_binding(db, binding_id, owner, **values) -> bool:
    """仅当前持有者可在租约内登记运行状态或续租。"""
    result = await db.execute(update(ChannelBinding).where(*_owned(binding_id, owner)).values(**values))
    return bool(result.rowcount)


async def release_binding(db, binding_id, owner):
    """退出后只能清除自己的租约，即使租约刚过期也不能覆盖接班 worker。"""
    await db.execute(
        update(ChannelBinding)
        .where(ChannelBinding.id == binding_id, ChannelBinding.lease_owner == owner)
        .values(lease_until=None, lease_owner=None, status="offline")
    )
