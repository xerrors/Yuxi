"""按绑定租用长连接，多个 worker 共享持久发件队列。"""

import asyncio
import uuid
from datetime import timedelta

from yuxi.infrastructure.crypto import get_encryption_cipher
from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.assistant.repositories import channel_bindings as bindings
from yuxi.modules.assistant.services.channels import receive_direct
from yuxi.modules.assistant.services.inbox import _require_receiver
from yuxi.modules.channels.repositories.outbox import get_delivery, pending_reply
from yuxi.modules.channels.registry import adapter_for
from yuxi.shared.datetime import utc_now

_LEASE = timedelta(seconds=45)
_FAILED = "有消息未完整送达，请检查机器人发消息权限、可用范围或原消息状态"
_RETRYING = "飞书发送失败，正在重试"


async def claim(db, binding_id, owner):
    """条件更新保证同一时刻只有一个有效的连接持有者。"""
    return await bindings.claim_binding(db, binding_id, owner, _LEASE)


async def deliver_next(db, binding_id, owner):
    """只发送队首，发送期间持绑定锁，解绑成功后没有在途发送。"""
    binding = await bindings.lock_owned_binding(db, binding_id, owner)
    if binding is None:
        return False
    reply = await pending_reply(db, binding_id)
    if reply is None or reply.due_at > utc_now():
        return False
    await _require_receiver(db, binding.uid)
    delivery = await get_delivery(db, reply.delivery_message_id)
    adapter = adapter_for(binding.provider)
    chunk = reply.body[reply.position : reply.position + adapter.text_limit]
    key = str(uuid.uuid5(uuid.UUID(reply.dedup_key), str(reply.position)))
    try:
        secret = get_encryption_cipher().decrypt(binding.credential.encode()).decode()
        async with asyncio.timeout(15):
            if reply.message_id is not None:
                await adapter.reply(binding.account, secret, reply.message_id, chunk, key)
            elif binding.peer:
                await adapter.send(binding.account, secret, binding.peer, chunk, key)
            else:
                raise ValueError("渠道未配对")
    except Exception:
        reply.attempts += 1
        if reply.attempts < 5:
            reply.due_at = utc_now() + timedelta(seconds=2**reply.attempts)
            if binding.delivery_error != _FAILED:
                binding.delivery_error = _RETRYING
            if delivery is not None:
                delivery.status, delivery.error = "retrying", _RETRYING
            return False
        # 同一交付的中间段耗尽重试后，不能跳过缺口继续发送尾段。
        binding.delivery_error = _FAILED
        if delivery is not None:
            delivery.status, delivery.error = "failed", _FAILED
    else:
        if binding.delivery_error != _FAILED:
            binding.delivery_error = None
        reply.position += len(chunk)
        reply.attempts = 0
        if reply.position < len(reply.body):
            if delivery is not None:
                delivery.status, delivery.error = "queued", None
            return True
        if delivery is not None:
            delivery.status, delivery.error = "sent", None
    reply.due_at = reply.body = None
    return True


async def _deliver(binding_id, owner):
    while True:
        async with pg_manager.get_async_session_context() as db:
            sent = await deliver_next(db, binding_id, owner)
        if not sent:
            await asyncio.sleep(1)


async def _listen(binding, owner):
    async def ready():
        async with pg_manager.get_async_session_context() as db:
            if not await bindings.update_owned_binding(db, binding.id, owner, status="connected"):
                raise ConnectionError("渠道已失效")

    async def receive(message):
        async with pg_manager.get_async_session_context() as db:
            await receive_direct(db, binding.id, owner, message)

    adapter = adapter_for(binding.provider)
    secret = get_encryption_cipher().decrypt(binding.credential.encode()).decode()
    while True:
        try:
            await adapter.listen(binding.account, secret, ready, receive)
        except Exception:
            # SDK 异常可能包含凭据、URL 或私聊正文，不记录原文。
            logger.warning("消息渠道连接中断，稍后重试 provider={}", binding.provider)
        async with pg_manager.get_async_session_context() as db:
            await bindings.update_owned_binding(db, binding.id, owner, status="retrying")
        await asyncio.sleep(15)


async def _renew(binding_id, owner):
    while True:
        await asyncio.sleep(10)
        async with pg_manager.get_async_session_context() as db:
            if not await bindings.update_owned_binding(db, binding_id, owner, lease_until=utc_now() + _LEASE):
                return


async def _serve(binding_id):
    owner = str(uuid.uuid4())
    async with pg_manager.get_async_session_context() as db:
        binding = await claim(db, binding_id, owner)
    if binding is None:
        return
    tasks = [asyncio.create_task(coro) for coro in (_listen(binding, owner), _deliver(binding_id, owner), _renew(binding_id, owner))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with pg_manager.get_async_session_context() as db:
            await bindings.release_binding(db, binding_id, owner)


async def supervise_channels():
    """按用户启停渠道，worker 终止或失联后释放或过期接管。"""
    active = {}
    try:
        while True:
            try:
                async with pg_manager.get_async_session_context() as db:
                    leases = await bindings.active_leases(db)
                for key, task in list(active.items()):
                    if key not in leases:
                        task.cancel()
                    if task.done():
                        active.pop(key)
                        if not task.cancelled() and task.exception():
                            logger.warning("消息渠道工作异常，将重新连接")
                for key, until in leases.items():
                    if key not in active and (until is None or until <= utc_now()):
                        active[key] = asyncio.create_task(_serve(key))
            except Exception:
                logger.warning("读取消息渠道失败，将重新扫描")
            await asyncio.sleep(5)
    finally:
        for task in active.values():
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)
