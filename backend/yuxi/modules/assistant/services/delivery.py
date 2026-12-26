"""本人助理交付。仅主会话可按已消费的输入与有效绑定向私聊发件。"""

import json
from dataclasses import dataclass

from yuxi.modules.agents.deliveries import read_published_delivery, source_channel
from yuxi.modules.agents.services.queue_control import require_tree_running
from yuxi.modules.assistant.repositories import outbox
from yuxi.modules.assistant.repositories.channel_bindings import paired_binding
from yuxi.modules.assistant.repositories.origins import direct_origin, is_web_batch, is_web_request
from yuxi.modules.channels.models import ChannelDelivery, ChannelRoute, ChannelWakeup
from yuxi.modules.channels.repositories import outbox as channel_outbox
from yuxi.modules.channels.registry import is_delivery_channel
from yuxi.shared.errors import InvalidInputError, PermissionDeniedError, StateConflictError


async def authorize_wakeup_delivery(db, run, channel: str) -> dict:
    """在本人直接请求中授权一次预约发送，飞书授权绑定当前私聊身份。"""
    if not is_delivery_channel(channel):
        raise InvalidInputError("不支持该发送渠道")
    origin = await direct_origin(db, run)
    if run.app_id is not None or origin is None or await outbox.assistant_main_thread(db, run) != run.thread_id:
        raise PermissionDeniedError("只有本人直接请求可以指定后台交付渠道")
    if channel == "web":
        return {"channel": "web"}
    binding_id = None
    if origin.source == "assistant_channel":
        route, provider = await outbox.reply_route(db, run, origin)
        if route is None or route.binding_id is None or provider != channel:
            raise StateConflictError(channel_outbox.UNBOUND)
        binding_id = route.binding_id
    elif not await is_web_batch(db, run):
        raise PermissionDeniedError("请在网页或已配对私聊指定飞书交付")
    binding = await paired_binding(db, run.uid, channel, binding_id=binding_id)
    if binding is None:
        raise StateConflictError(channel_outbox.UNBOUND)
    return {"channel": channel, "binding_id": binding.id}


async def inherit_route(db, run, wakeup):
    """明确指定网页时无需记录私聊地址，其余预约沿用本人来信。"""
    condition = wakeup.condition_data or {}
    delivery = condition.get(outbox.WAKEUP_DELIVERY_KEY)
    if delivery and delivery["channel"] == "web":
        return
    origin = await direct_origin(db, run) or run
    route, _ = await outbox.reply_route(db, run, origin)
    if route:
        await db.flush()
        db.add(ChannelWakeup(wakeup_id=wakeup.id, inbox_id=route.inbox_id))


@dataclass(frozen=True, slots=True)
class _Destination:
    """本次回复的授权范围。原消息地址与主动私聊的固定绑定不能互相替代。"""

    source: str
    target: str
    binding_id: str | None = None
    route: ChannelRoute | None = None
    error: str | None = None


async def _destination(db, run, requested, *, main_thread_id: str) -> _Destination:
    if requested is not None and not is_delivery_channel(requested):
        raise ValueError("不支持该发送渠道")
    if run.thread_id != main_thread_id:
        if requested and requested != "web":
            raise ValueError("独立助理会话只能在本会话回复")
        return _Destination(source_channel(run.source, run.channel), "web")
    direct = await direct_origin(db, run)
    origin = direct or run
    source = source_channel(origin.source, origin.channel)

    locked = await outbox.wakeup_delivery(db, run) if direct is None and run.source == "assistant_wakeup" else None
    route, provider = await outbox.reply_route(db, run, origin)
    if locked is not None:
        if not isinstance(locked, dict) or not is_delivery_channel(locked.get("channel")):
            raise ValueError("预约渠道无效")
        target = locked["channel"]
        pinned = locked.get("binding_id")
        if target != "web" and (not isinstance(pinned, str) or not pinned):
            raise ValueError("预约渠道无效")
        error = "此预约只能发送到用户已指定的渠道" if requested and requested != target else None
        return _Destination(source, target, pinned, route, error)

    target = requested or provider or (source if origin.source == "assistant_channel" else "web")
    if target == "web":
        return _Destination(source, target)
    if route or origin.source == "assistant_channel":
        # 解绑后的来信仍有路由，但绝不能把空 binding_id 当作查找任意新账号。
        if route is None or not route.binding_id or provider != target:
            return _Destination(source, target, error=channel_outbox.UNBOUND)
        return _Destination(source, target, route.binding_id, route)
    if (direct is not None or (run.run_type == "resume" and is_web_request(run))) and await is_web_batch(db, run):
        return _Destination(source, target)
    return _Destination(source, target, error="本次执行没有向外部渠道主动发送的授权")


async def publish_reply(db, run, message, item) -> None:
    """随正式工具消息提交交付结果。重放复用原文和原去向。"""
    if (message.extra_metadata or {}).get("tool_name") != "send" or item.get("call_id") != message.operation_id or run.app_id is not None:
        return
    main_thread_id = await outbox.assistant_main_thread(db, run)
    if main_thread_id is None:
        return
    if await channel_outbox.get_delivery(db, message.id):
        original = message.extra_metadata["public_items"]["output"]
        item.clear()
        item.update(original)
        return
    if message.execution_status != "completed" or item.get("status") != "completed":
        return
    body = read_published_delivery(item.get("output"))
    if not body:
        return
    await require_tree_running(db, run)
    try:
        dest = await _destination(db, run, body.get("channel"), main_thread_id=main_thread_id)
    except ValueError as exc:
        item.update(status="failed", output=json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return
    parts = body.get("parts") or [{"type": "text", "text": body["content"]}]
    text = "\n".join(part["text"] if part["type"] == "text" else "［请在 Yuxi 助理中查看附件］" for part in parts)
    await _register(db, run, message, dest, key=item["id"], text=text)


async def _register(db, run, message, dest: _Destination, *, key: str, text: str) -> None:
    """在同一事务校验绑定、登记交付状态、写入去重发件队列。"""
    text = text.replace("\x00", "")
    error = dest.error
    binding = None
    if dest.target != "web" and not error:
        binding = await paired_binding(db, run.uid, dest.target, binding_id=dest.binding_id)
        if binding is None:
            error = channel_outbox.UNBOUND
    if binding and not text.strip():
        error = "私聊消息没有可发送的文本"
    status = "failed" if error else ("queued" if binding else "sent")
    db.add(ChannelDelivery(message_id=message.id, source=dest.source, target=dest.target, status=status, error=error))
    if status == "queued":
        await db.flush()
        await channel_outbox.enqueue_reply(
            db,
            binding.id,
            dest.route.message_id if dest.route and dest.route.binding_id == binding.id else None,
            f"{binding.id}:{key}",
            text,
            delivery_message_id=message.id,
        )


async def withdraw_binding(db, binding_id: str) -> None:
    """解绑调用方已持有绑定锁，保留历史交付，回复正文随后由外键级联清除。"""
    await channel_outbox.withdraw_pending(db, binding_id)
