"""个人助理的渠道绑定、私聊配对和可信收件。"""

import json
import secrets
import uuid
from datetime import timedelta

from sqlalchemy.exc import IntegrityError

from yuxi.infrastructure.crypto import get_encryption_cipher
from yuxi.modules.agents.deliveries import serialize_delivery
from yuxi.modules.agents.models.inbox import AgentInbox
from yuxi.modules.assistant.repositories import channel_bindings as bindings
from yuxi.modules.assistant.repositories.conversation import AssistantConversationRepository
from yuxi.modules.assistant.repositories.inbox import AgentInboxRepository
from yuxi.modules.assistant.services.delivery import withdraw_binding
from yuxi.modules.channels.base import DirectMessage
from yuxi.modules.channels.models import ChannelBinding, ChannelPairing, ChannelRoute
from yuxi.modules.channels.repositories.outbox import enqueue_reply
from yuxi.modules.channels.registry import adapter_for
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, ResourceNotFoundError, StateConflictError


async def _require_receiver(db, uid):
    """延迟读取收件人，避免渠道服务与输入执行图形成导入环。"""
    from yuxi.modules.assistant.services.inbox import _require_receiver as require_receiver

    return await require_receiver(db, uid)


async def _binding(db, uid, provider):
    binding = await bindings.lock_binding(db, uid, provider)
    if binding is None:
        raise ResourceNotFoundError("消息渠道未绑定")
    return binding


def _cipher():
    try:
        return get_encryption_cipher()
    except ValueError:
        raise StateConflictError("未配置渠道凭据加密密钥，请联系管理员") from None


async def _pair(db, binding, request_id, action):
    record = await db.get(ChannelPairing, request_id)
    if record:
        if record.binding_id != binding.id or record.action != action or not record.encrypted_code or record.expires_at <= utc_now():
            raise StateConflictError("配对请求已失效，请重新生成")
        code = _cipher().decrypt(record.encrypted_code.encode()).decode()
    else:
        await bindings.revoke_pairings(db, binding.id)
        code = secrets.token_urlsafe(16)
        record = ChannelPairing(
            request_id=request_id,
            binding_id=binding.id,
            action=action,
            encrypted_code=_cipher().encrypt(code.encode()).decode(),
            expires_at=utc_now() + timedelta(minutes=10),
        )
        db.add(record)
    return {"command": "/pair " + code, "expires_at": record.expires_at}


async def list_send_channels(db, uid, thread_id):
    """列出主会话可用的发送渠道，不暴露接收者、密钥或绑定编号。"""
    receiver = await _require_receiver(db, uid)
    if receiver.thread_id != thread_id:
        raise ResourceNotFoundError("助理对话不存在")
    providers = await bindings.paired_providers(db, uid)
    return [{"channel": "web", "name": "网页"}, *({"channel": provider, "name": adapter_for(provider).name} for provider in providers)]


async def read_deliveries(db, uid, message_ids):
    """只回读本人主会话中的指定消息状态。"""
    receiver = await _require_receiver(db, uid)
    rows = await AssistantConversationRepository(db).list_deliveries(session_id=receiver.id, message_ids=message_ids)
    return {row.message_id: serialize_delivery(row) for row in rows}


async def list_bindings(db, uid):
    """不回传密钥、配对码或平台人员标识。"""
    await _require_receiver(db, uid)
    rows = await bindings.list_bindings(db, uid)
    return [
        {
            "provider": row.provider,
            "account": row.account,
            "paired": bool(row.peer and row.conversation),
            "status": row.status if row.lease_until and row.lease_until > utc_now() else "offline",
            "delivery_error": row.delivery_error,
        }
        for row in rows
    ]


async def connect(db, uid, provider, account, secret, *, request_id, test_only=False):
    """先校验机器人身份，再加密保存。测试不会启动订阅或保存凭据。"""
    await _require_receiver(db, uid)
    adapter = adapter_for(provider)
    try:
        await adapter.verify(account, secret)
    except Exception:
        raise InvalidInputError("机器人验证失败，请检查应用凭据、机器人能力和网络连接") from None
    if test_only:
        return {"ok": True}
    binding = await bindings.lock_binding(db, uid, provider)
    try:
        if binding is None:
            binding = ChannelBinding(
                id=str(uuid.uuid4()), uid=uid, provider=provider, account=account, credential=_cipher().encrypt(secret.encode()).decode()
            )
            db.add(binding)
            await db.flush()
        elif (
            binding.account != account
            or not await db.get(ChannelPairing, request_id)
            or not secrets.compare_digest(_cipher().decrypt(binding.credential.encode()), secret.encode())
        ):
            raise StateConflictError("该渠道或机器人已绑定，请先解绑")
        response = await _pair(db, binding, request_id, "bind")
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise StateConflictError("该渠道或机器人已绑定，请先解绑") from None
    return response


async def renew_pairing(db, uid, provider, request_id):
    """已配对的身份不可覆盖。"""
    binding = await _binding(db, uid, provider)
    await _require_receiver(db, uid)
    if binding.peer:
        raise StateConflictError("渠道已配对")
    result = await _pair(db, binding, request_id, "renew")
    await db.commit()
    return result


async def disconnect(db, uid, provider):
    """删除凭据、待发回复并撤销原连接，不影响已受理的请求。"""
    binding = await _binding(db, uid, provider)
    await bindings.revoke_pairings(db, binding.id)
    await withdraw_binding(db, binding.id)
    await db.delete(binding)
    await db.commit()


async def receive_direct(db, binding_id, owner, message: DirectMessage):
    """先锁定仍有效的连接，再把配对私聊按平台消息 ID 幂等写入收件箱。"""
    binding = await bindings.lock_owned_binding(db, binding_id, owner)
    if not binding:
        raise StateConflictError("渠道连接已失效")
    body = message.text.strip()
    if not body or "\x00" in body or not message.peer or not message.conversation or not message.message_id:
        return
    if body == "/pair" or body.startswith("/pair "):
        if binding.peer:
            return
        record = await bindings.active_pairing(db, binding.id)
        if not record or not secrets.compare_digest(_cipher().decrypt(record.encrypted_code.encode()), body[6:].strip().encode()):
            return
        await _require_receiver(db, binding.uid)
        binding.peer, binding.conversation = message.peer, message.conversation
        record.encrypted_code = None
        await enqueue_reply(db, binding.id, message.message_id, f"pair:{binding.id}", "已配对。现在可以在这里直接给助理发消息了。")
    elif binding.peer == message.peer and binding.conversation == message.conversation:
        receiver = await _require_receiver(db, binding.uid)
        identity = json.dumps([binding.provider, binding.account, message.message_id])
        inbox_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "channel:" + identity))
        if await db.get(AgentInbox, inbox_id):
            return
        if len(body) > 12000:
            await enqueue_reply(db, binding.id, message.message_id, identity, "消息超过 12000 字，请分开发送。")
        else:
            inbox = AgentInboxRepository(db)
            await inbox.receive(
                inbox_id=inbox_id,
                uid=binding.uid,
                thread_id=receiver.thread_id,
                source=binding.provider,
                title=f"{adapter_for(binding.provider).name}私聊 · {body[:100]}",
                content=body,
            )
            db.add(ChannelRoute(inbox_id=inbox_id, binding_id=binding.id, message_id=message.message_id))
            # 暂停和受控等待会在扫描前被过滤，此时只能由渠道告知本人已收件。
            if await inbox.queue_blocked(receiver):
                await enqueue_reply(
                    db,
                    binding.id,
                    message.message_id,
                    f"held:{inbox_id}",
                    "已存入收件箱。收到消息时主对话暂时无法开始新任务，请在网页端的助理主对话查看暂停状态或待确认请求。恢复后会继续处理。",
                )
    await db.commit()
