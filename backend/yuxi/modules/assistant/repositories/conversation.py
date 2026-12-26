"""助理主聊天的来源消息分页，不改写全体会话共用的公开 item。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Integer, String, and_, cast, func, literal, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.messages import published_tool_output_condition
from yuxi.modules.agents.repositories.pagination import order_page
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.agents.models.inbox import AgentInbox
from yuxi.modules.assistant.models.inbox import ASSISTANT_MAIL_SOURCE
from yuxi.modules.assistant.repositories.visibility import assistant_internal_input_condition, published_delivery_condition
from yuxi.modules.channels.models import ChannelDelivery, ChannelRoute, ChannelWakeup

_NOTICE_LIMIT = 100


class AssistantConversationRepository:
    """按授权主会话选择能成为用户可见气泡的持久消息。"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def referenced_letters(self, *, uid: str, thread_id: str, run_id: str, ids: list[str]):
        """只解析本段用户原话明确引用、并属于本人登记主会话的信件。"""
        direct_request = (
            select(AgentInput.id)
            .join(Message, Message.source_input_id == AgentInput.id)
            .where(
                AgentInput.uid == uid,
                AgentInput.thread_id == thread_id,
                AgentInput.app_id.is_(None),
                AgentInput.source.in_(DIRECT_INPUT_SOURCES),
                AgentInput.consumed_run_id == run_id,
                Message.role == "user",
                func.strpos(Message.content, '@work:"inbox:' + AgentInbox.id + " ") > 0,
            )
            .correlate(AgentInbox)
            .exists()
        )
        statement = (
            select(AgentInbox)
            .join(Assistant, Assistant.main_thread_id == AgentInbox.thread_id)
            .where(Assistant.uid == uid, AgentInbox.uid == uid, AgentInbox.thread_id == thread_id, AgentInbox.id.in_(ids), direct_request)
        )
        return {letter.id: letter for letter in await self.db.scalars(statement)}

    async def created_session_titles(self, *, uid: str, app_id: str | None, targets: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """按会话与创建 Run 批量核对本页入口，归档会话仍可显示当前标题。"""
        if not targets:
            return {}
        statement = select(Session.thread_id, Session.created_by_run_id, Session.title).where(
            Session.uid == uid,
            Session.app_id == app_id,
            Session.status.in_(("active", "archived")),
            tuple_(Session.thread_id, Session.created_by_run_id).in_(targets),
        )
        return {(thread_id, run_id): title for thread_id, run_id, title in await self.db.execute(statement) if title}

    async def list_page(
        self,
        *,
        thread_id: str,
        uid: str,
        app_id: str | None,
        after: str | None,
        limit: int,
        order: str,
    ) -> tuple[list, bool, datetime | None]:
        """按来源消息 ID 分页。返回本页行、是否还有下一页，以及 after 对应消息的创建时间。"""
        source = self._candidates(thread_id=thread_id, uid=uid, app_id=app_id)
        anchor = None
        anchor_created = None
        if after is not None:
            try:
                after_id = int(after)
            except ValueError as exc:
                raise ValueError("after 不是当前 Session 的助理消息") from exc
            # 持久 Message.id 是 PostgreSQL INTEGER，超界游标与不存在的消息同样无效。
            if not 1 <= after_id <= 2**31 - 1:
                raise ValueError("after 不是当前 Session 的助理消息")
            cursor = (
                await self.db.execute(source.with_only_columns(Message.id, Message.created_at).where(Message.id == after_id))
            ).one_or_none()
            if cursor is None:
                raise ValueError("after 不是当前 Session 的助理消息")
            anchor = (cursor.id,)
            anchor_created = cursor.created_at
        statement = (
            order_page(source, columns=(Message.id,), anchor=anchor, order=order)
            .limit(limit + 1)
            .options(
                defer(AgentRun.input_payload, raiseload=True),
                defer(AgentRun.manifest, raiseload=True),
                defer(AgentRun.origin_metadata, raiseload=True),
            )
        )
        rows = list((await self.db.execute(statement)).all())
        return rows[:limit], len(rows) > limit, anchor_created

    @classmethod
    def _timeline_keys(cls, session: Session):
        """一条私聊始终以原件占一个位置。正式消息和收件只在本人的主会话内合并。"""
        messages = (
            select(
                # 工具记录在调用开始时创建，完成后才可见。旧交付没有结束时间则沿用创建时间。
                func.coalesce(Message.finished_at, Message.created_at).label("at"),
                ("message:" + func.lpad(cast(Message.id, String), 10, "0")).label("cursor"),
                Message.id.label("message_id"),
                literal(None, String).label("inbox_id"),
            )
            .outerjoin(AgentInput, AgentInput.id == Message.source_input_id)
            .where(
                Message.session_record_id == session.id,
                AgentInput.source.is_distinct_from("assistant_channel"),
                cls._visible_message(),
            )
        )
        receipts = (
            select(AgentInbox.created_at, "inbox:" + AgentInbox.id, literal(None, Integer), AgentInbox.id)
            .outerjoin(ChannelRoute, ChannelRoute.inbox_id == AgentInbox.id)
            .outerjoin(AgentInput, cls._channel_input_link())
            .where(
                AgentInbox.uid == session.uid,
                AgentInbox.thread_id == session.thread_id,
                or_(
                    and_(ChannelRoute.inbox_id.is_not(None), or_(AgentInbox.input_id.is_(None), AgentInput.id.is_not(None))),
                    and_(AgentInbox.source == ASSISTANT_MAIL_SOURCE, AgentInbox.sender_uid.is_not(None)),
                ),
            )
        )
        return messages.union_all(receipts).subquery()

    async def list_timeline(
        self, session: Session, *, after: str | None, limit: int, order: str, refresh_ids: list[str]
    ) -> tuple[list, bool, datetime | None, list]:
        """先按不可变位置分页，再在同一条 SQL 内读取正式消息和交付状态。指定回读不占页大小。"""
        keys = self._timeline_keys(session)
        columns = (keys.c.at, keys.c.cursor)
        anchor = None
        if after is not None:
            at = await self.db.scalar(select(keys.c.at).where(keys.c.cursor == after))
            if at is None:
                raise ValueError("游标不属于当前助理对话")
            anchor = (at, after)

        page = order_page(select(keys, literal(False).label("refresh")), columns=columns, anchor=anchor, order=order).limit(limit + 1)
        if refresh_ids:
            page = page.union_all(select(keys, literal(True)).where(keys.c.cursor.in_(refresh_ids)))
        window = page.subquery()
        # 私聊由渠道入口构造单条原话。消费事务只补充执行归属，不改变时间或分页身份。
        statement = (
            select(
                window.c.cursor,
                window.c.at,
                window.c.refresh,
                window.c.inbox_id,
                Message,
                AgentRun,
                ChannelDelivery,
                AgentInbox,
                AgentInput.source,
                AgentInput.channel,
                AgentInput.status.label("input_status"),
                AgentInbox.input_id,
                AgentInbox.delivery_error.is_not(None).label("failed"),
                ChannelRoute.binding_id.is_(None).label("unbound"),
                AgentInbox.created_at.label("inbox_received_at"),
                self._wakeup_provider(session.uid, session.thread_id).label("wakeup_provider"),
            )
            .select_from(window)
            .outerjoin(AgentInbox, AgentInbox.id == window.c.inbox_id)
            .outerjoin(ChannelRoute, ChannelRoute.inbox_id == AgentInbox.id)
            .outerjoin(
                Message,
                or_(
                    Message.id == window.c.message_id,
                    and_(
                        ChannelRoute.inbox_id.is_not(None),
                        Message.source_input_id == AgentInbox.input_id,
                        Message.input_position == 0,
                        Message.session_record_id == session.id,
                    ),
                ),
            )
            .outerjoin(AgentRun, AgentRun.id == Message.run_id)
            .outerjoin(AgentInput, AgentInput.id == func.coalesce(AgentInbox.input_id, Message.source_input_id))
            .outerjoin(ChannelDelivery, ChannelDelivery.message_id == Message.id)
            .options(
                defer(AgentRun.input_payload, raiseload=True),
                defer(AgentRun.manifest, raiseload=True),
                defer(AgentRun.origin_metadata, raiseload=True),
            )
        )
        rows = await self.db.execute(order_page(statement, columns=(window.c.at, window.c.cursor), order=order))
        data, refreshed = [], []
        for row in rows:
            (refreshed if row.refresh else data).append(row)
        return data[:limit], len(data) > limit, anchor[0] if anchor else None, refreshed

    @staticmethod
    def _channel_input_link():
        """可信收件与已投递 Input 的身份必须一致。"""
        return and_(
            AgentInput.id == AgentInbox.input_id,
            AgentInput.uid == AgentInbox.uid,
            AgentInput.thread_id == AgentInbox.thread_id,
            AgentInput.app_id.is_(None),
            AgentInput.source == "assistant_channel",
            AgentInput.channel == AgentInbox.source,
            AgentInput.external_id == AgentInbox.id,
        )

    async def list_deliveries(self, *, session_id: int, message_ids: list[int]) -> list[ChannelDelivery]:
        """在已授权主会话内按来源消息 ID 回读单条交付状态。"""
        rows = await self.db.scalars(
            select(ChannelDelivery)
            .join(Message)
            .where(Message.session_record_id == session_id, ChannelDelivery.message_id.in_(message_ids))
        )
        return list(rows)

    async def list_terminal_runs(
        self,
        *,
        thread_id: str,
        uid: str,
        app_id: str | None,
        lower: datetime | None,
        upper: datetime | None,
        page_run_ids: list[str],
    ) -> list[AgentRun]:
        """读取页时间范围内的独立失败或取消提示，本页已有的 Run 不占提示名额。"""
        statement = select(AgentRun).where(
            AgentRun.thread_id == thread_id,
            AgentRun.uid == uid,
            AgentRun.app_id == app_id,
            AgentRun.status.in_(("failed", "cancelled")),
            AgentRun.id.not_in(page_run_ids),
        )
        # 进度消息可以早于终态；缺少结束时间的旧记录仍按创建时间展示。
        notice_at = func.coalesce(AgentRun.finished_at, AgentRun.created_at)
        if lower is not None:
            statement = statement.where(notice_at >= lower)
        if upper is not None:
            statement = statement.where(notice_at < upper)
        statement = (
            statement.order_by(notice_at.desc(), AgentRun.id.desc())
            .limit(_NOTICE_LIMIT)
            .options(
                defer(AgentRun.input_payload, raiseload=True),
                defer(AgentRun.manifest, raiseload=True),
                defer(AgentRun.origin_metadata, raiseload=True),
            )
        )
        return list((await self.db.scalars(statement)).all())

    @staticmethod
    def _visible_message():
        """主聊天只展示本人消息、明确交付和已发布的会话创建回执。"""
        visible_user = and_(
            Message.role == "user",
            or_(Message.message_type.is_(None), Message.message_type != "resume"),
            or_(AgentInput.id.is_(None), ~assistant_internal_input_condition(AgentInput)),
        )
        return or_(visible_user, published_delivery_condition(), published_tool_output_condition("create_session"))

    @staticmethod
    def _wakeup_provider(uid: str, thread_id: str):
        return (
            select(AgentInbox.source)
            .join(ChannelWakeup, ChannelWakeup.inbox_id == AgentInbox.id)
            .where(
                ChannelWakeup.wakeup_id == AgentRun.external_id,
                AgentRun.source == "assistant_wakeup",
                AgentInbox.uid == uid,
                AgentInbox.thread_id == thread_id,
            )
            .correlate(AgentRun)
            .scalar_subquery()
        )

    @classmethod
    def _candidates(cls, *, thread_id: str, uid: str, app_id: str | None):
        """旧公开协议继续按正式 Message 编号分页。"""
        return (
            select(
                Message,
                AgentRun,
                AgentInput.source,
                AgentInput.channel,
                ChannelDelivery,
                cls._wakeup_provider(uid, thread_id).label("wakeup_provider"),
                cast(Message.id, String).label("cursor"),
                Message.created_at.label("at"),
                ChannelRoute.inbox_id,
                AgentInbox.created_at.label("inbox_received_at"),
            )
            .join(Session, Message.session_record_id == Session.id)
            .outerjoin(AgentRun, Message.run_id == AgentRun.id)
            .outerjoin(AgentInput, Message.source_input_id == AgentInput.id)
            .outerjoin(ChannelDelivery, Message.id == ChannelDelivery.message_id)
            .outerjoin(
                AgentInbox,
                and_(
                    AgentInbox.input_id == AgentInput.id,
                    AgentInput.source == "assistant_channel",
                    AgentInput.channel == AgentInbox.source,
                    AgentInput.external_id == AgentInbox.id,
                    AgentInbox.thread_id == thread_id,
                    AgentInbox.uid == uid,
                ),
            )
            .outerjoin(ChannelRoute, ChannelRoute.inbox_id == AgentInbox.id)
            .where(Session.thread_id == thread_id, Session.uid == uid, Session.app_id == app_id, cls._visible_message())
        )
