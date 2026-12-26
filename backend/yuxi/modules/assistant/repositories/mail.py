"""站内信的只读邮箱投影。收件人的执行与工作区数据不进入往来。"""

from sqlalchemy import and_, case, func, or_, select, tuple_

from yuxi.modules.assistant.models.inbox import ASSISTANT_MAIL_SOURCE, AgentInbox
from yuxi.modules.identity.models import User
from yuxi.shared.errors import InvalidInputError


def latest_mail_per_group(query):
    """先筛选再取每组最新匹配原件，最后才对代表信分页，避免同一组在后续页重现。"""
    position = func.row_number().over(
        partition_by=(AgentInbox.uid, AgentInbox.sender_uid, func.coalesce(AgentInbox.mail_root_id, AgentInbox.id)),
        order_by=(AgentInbox.created_at.desc(), AgentInbox.id.desc()),
    )
    ranked = query.with_only_columns(AgentInbox.id, position.label("pos")).where(AgentInbox.source == ASSISTANT_MAIL_SOURCE).subquery()
    latest = select(ranked.c.id).where(ranked.c.pos == 1)
    return query.where(or_(AgentInbox.source != ASSISTANT_MAIL_SOURCE, AgentInbox.id.in_(latest)))


class MailHistoryRepository:
    """只认本人发出的站内信和本人当前主会话收到的站内信。"""

    def __init__(self, db, *, uid: str, thread_id: str):
        """绑定已鉴权的查阅人。"""
        self.db = db
        self.uid = uid
        self.thread_id = thread_id

    @staticmethod
    def _letters():
        """已发送仅从收件原件取信头和正文。对方改名后按公开目录显示，注销后只保留原账号。"""
        return (
            select(
                AgentInbox.id,
                AgentInbox.uid,
                AgentInbox.sender_uid,
                AgentInbox.sender_name,
                AgentInbox.created_at,
                AgentInbox.title,
                AgentInbox.content,
                AgentInbox.mail_root_id,
                User.username.label("recipient_name"),
            )
            .outerjoin(User, and_(User.uid == AgentInbox.uid, User.is_deleted == 0, User.user_kind == "human"))
            .where(AgentInbox.source == ASSISTANT_MAIL_SOURCE)
        )

    async def sent(self, *, inbox_id: str | None, text: str, received_between, cursor: str | None, limit: int):
        """只沿本人发件方向查找，单封定位独立于当前搜索。"""
        query = self._letters().where(AgentInbox.sender_uid == self.uid)
        if inbox_id is not None:
            return (await self.db.execute(query.where(AgentInbox.id == inbox_id))).all()
        if text:
            query = query.where(
                or_(
                    *(col.icontains(text, autoescape=True) for col in (AgentInbox.title, AgentInbox.content, AgentInbox.uid, User.username))
                )
            )
        if received_between:
            start, end = received_between
            query = query.where(AgentInbox.created_at >= start, AgentInbox.created_at < end)
        return await self._page(query, cursor, limit, group=True)

    def _visible(self, roots):
        """首封编号是查找线索，不能单独赋予跨账号或跨主会话的阅读权限。"""
        return and_(
            AgentInbox.source == ASSISTANT_MAIL_SOURCE,
            or_(AgentInbox.id.in_(roots), AgentInbox.mail_root_id.in_(roots)),
            or_(
                AgentInbox.sender_uid == self.uid,
                and_(AgentInbox.uid == self.uid, AgentInbox.thread_id == self.thread_id),
            ),
        )

    def _peer(self):
        return case((AgentInbox.sender_uid == self.uid, AgentInbox.uid), else_=AgentInbox.sender_uid)

    def group_key(self, row):
        """对方账号与首封编号共同标识本人的一组往来。"""
        return (row.uid if row.sender_uid == self.uid else row.sender_uid, row.mail_root_id or row.id)

    async def counts(self, letters) -> dict:
        """整页批量统计双向信件数，包含回复旧信后仍没有首封字段的原件。"""
        roots = {row.mail_root_id or row.id for row in letters}
        if not roots:
            return {}
        peer = self._peer()
        root = func.coalesce(AgentInbox.mail_root_id, AgentInbox.id)
        query = select(peer, root, func.count()).where(self._visible(roots)).group_by(peer, root)
        return {(peer, root): count for peer, root, count in await self.db.execute(query)}

    async def correspondence(self, anchor, *, cursor: str | None, limit: int):
        """只在已获准查阅的原件与同一对参与者之间翻页，不重复当前原件。"""
        peer, root = self.group_key(anchor)
        query = self._letters().where(self._visible([root]), self._peer() == peer, AgentInbox.id != anchor.id)
        return await self._page(query, cursor, limit)

    async def _page(self, query, cursor, limit, *, group: bool = False):
        """组内可能已有更新的代表信，游标仍由本人有权读取的原件定位。"""
        order = (AgentInbox.created_at, AgentInbox.id)
        if cursor is not None:
            created = await self.db.scalar(query.with_only_columns(AgentInbox.created_at).where(AgentInbox.id == cursor))
            if created is None:
                raise InvalidInputError("站内信分页游标已失效")
        if group:
            query = latest_mail_per_group(query)
        if cursor is not None:
            query = query.where(tuple_(*order) < (created, cursor))
        return (await self.db.execute(query.order_by(*(key.desc() for key in order)).limit(limit))).all()
