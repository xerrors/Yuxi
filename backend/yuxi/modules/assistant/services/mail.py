"""个人助理的站内通信。发件方来自执行租约，目标始终是收件人的助理。"""

import json
import re
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.bootstrap.capabilities import assistant_enabled
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services.queue_control import require_tree_running
from yuxi.modules.assistant.models.inbox import ASSISTANT_MAIL_SOURCE
from yuxi.modules.assistant.repositories.inbox import AgentInboxRepository, InboxSender
from yuxi.modules.assistant.services.inbox import _require_receiver
from yuxi.shared.errors import InvalidInputError, PermissionDeniedError, ResourceNotFoundError

_PAGE_SIZE = 20
# 与编辑器的提及格式一致。被引用的标题即使包含命令或转义引号，也不是用户写下的要求。
_REFERENCE = re.compile(r'@[a-z]+:(?:"(?:[^"\\]|\\.)*"|[^\s"]+)')
_INBOX_REFERENCE = re.compile(r'@work:"inbox:([a-zA-Z0-9_-]{1,64}) ')


@dataclass(frozen=True, slots=True)
class AssistantMailService:
    """仅持有本次个人助理运行的身份，工具参数不接收发件人。"""

    db: AsyncSession
    uid: str
    thread_id: str
    run_id: str
    worker_id: str

    async def _sender(self) -> InboxSender:
        if not assistant_enabled() or not all((self.uid, self.thread_id, self.run_id, self.worker_id)):
            raise PermissionDeniedError("需要当前个人助理的运行身份")
        sender = await AgentInboxRepository(self.db).active_sender(
            uid=self.uid, thread_id=self.thread_id, run_id=self.run_id, worker_id=self.worker_id, assistant_only=True
        )
        if sender is None:
            raise PermissionDeniedError("需要本人助理的有效运行和本次本人请求，收件事件不能自动转发或回信")
        return sender

    async def list_users(self, *, query: str, offset: int) -> dict:
        """稳定分页查找联系人，保留未启用助理的用户供区分。"""
        await self._sender()
        rows = await AgentInboxRepository(self.db).list_recipients(query=query.strip(), offset=offset, limit=_PAGE_SIZE + 1)
        return {"users": rows[:_PAGE_SIZE], "next_offset": offset + _PAGE_SIZE if len(rows) > _PAGE_SIZE else None}

    async def send(
        self, *, title: str, content: str, call_id: str, recipient_uid: str | None = None, reply_to_inbox_id: str | None = None
    ) -> dict:
        """按明确账号或本次本人引用的站内信原件投递，不透露收件方的会话或阅读情况。"""
        recipient_uid = (recipient_uid or "").strip()
        if bool(recipient_uid) == bool(reply_to_inbox_id):
            raise InvalidInputError("请指定一个收件账号或一封要回复的来信，两者只能填写一项")
        title, content = title.replace("\x00", "\ufffd").strip(), content.replace("\x00", "\ufffd").strip()
        if not title or not content or not call_id:
            raise InvalidInputError("站内信需要标题、正文和本次调用编号")
        repository = AgentInboxRepository(self.db)
        requests = await repository.mail_requests(uid=self.uid, thread_id=self.thread_id, run_id=self.run_id)
        # 合批时按账号发给引用信的原发件人，也只能使用引用那封信的本人 Input。
        ids = {key for text in requests for key in _INBOX_REFERENCE.findall(text)}
        origins = await repository.mail_origins(uid=self.uid, thread_id=self.thread_id, ids=ids)
        reply_to = origins.get(reply_to_inbox_id) if reply_to_inbox_id else None
        if reply_to_inbox_id:
            if reply_to is None:
                raise InvalidInputError("只能回复本人在本次请求中引用的站内信")
            recipient_uid = reply_to.sender_uid
            refs = {reply_to_inbox_id}
        else:
            refs = {key for key, mail in origins.items() if mail.sender_uid == recipient_uid}
        if refs:
            requests = [text for text in requests if refs.intersection(_INBOX_REFERENCE.findall(text))]

        try:
            receiver = await _require_receiver(self.db, recipient_uid, lock_user=True)
        except ResourceNotFoundError:
            receiver = None
        # 等到收件人可用后再按 Session → Run 加锁。停止意图可能已提交，而逐成员取消尚未完成。
        await SessionRepository(self.db).lock_session_by_thread_id(self.thread_id)
        sender = await self._sender()
        await require_tree_running(self.db, await self.db.get(AgentRun, self.run_id))
        if receiver is None:
            raise ResourceNotFoundError("用户不存在或未启用助理，站内信未送达")
        if not any(_REFERENCE.sub("", text).strip() for text in requests):
            raise PermissionDeniedError("仅引用资料不能授权发信，请补充明确的发信要求")

        # 同一次工具调用不允许借重试改投他人。跨轮复用调用编号仍是新信。
        identity = json.dumps([ASSISTANT_MAIL_SOURCE, sender.uid, sender.turn_id, call_id], separators=(",", ":"))
        inbox_id = str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
        await repository.receive(
            inbox_id=inbox_id,
            uid=receiver.uid,
            thread_id=receiver.thread_id,
            source=ASSISTANT_MAIL_SOURCE,
            title=title,
            content=content,
            sender=sender,
            reply_to=reply_to,
        )
        await self.db.commit()
        return {"status": "received", "recipient_uid": recipient_uid, "inbox_id": inbox_id}
