"""收件事件的幂等接收、扫描与精确执行摘要。"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import all_, and_, any_, bindparam, case, false, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import ARRAY, insert

from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.models.inbox import AgentInbox
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.runs import AgentRunRepository, active_personal_tool_run
from yuxi.modules.agents.repositories.sessions import background_input_scan_condition
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.inbox import ASSISTANT_MAIL_SOURCE
from yuxi.modules.assistant.repositories.mail import latest_mail_per_group
from yuxi.modules.assistant.repositories.origins import direct_origin
from yuxi.modules.assistant.repositories.visibility import published_send_condition
from yuxi.modules.channels.models import ChannelRoute
from yuxi.modules.identity.models import User
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import StateConflictError


def pending_inbox_delivery():
    """站内信在原件入库时已送达，只有等待生成 Input 的事件需要投递。"""
    return and_(AgentInbox.source != ASSISTANT_MAIL_SOURCE, AgentInbox.input_id.is_(None))


@dataclass(frozen=True)
class InboxReferenceFilter:
    """能精确匹配本人收件身份或共同讨论主题的引用。"""

    inbox_ids: set[str]
    input_ids: set[str]
    github_subjects: set[str]


@dataclass(frozen=True)
class InboxHistoryFilter:
    """已按权限校验并解析的收件历史筛选条件。"""

    text: str = ""
    source: str | None = None
    received_between: tuple[datetime, datetime] | None = None
    inbox_id: str | None = None
    relation: InboxReferenceFilter | None = None
    followed_subjects: tuple[str, ...] = ()
    followed_only: bool = False
    failed_only: bool = False
    group_mail: bool = False


@dataclass(frozen=True, slots=True)
class MailOrigin:
    """从本人主会话的原件取得回信目标和首封编号。"""

    id: str
    sender_uid: str
    root_id: str


@dataclass(frozen=True, slots=True)
class InboxSender:
    """发件身份只取自当前执行的用户与业务轮次。"""

    uid: str
    username: str
    turn_id: str


class AgentInboxRepository:
    """调用方拥有接收或投递事务与 Thread 锁。"""

    def __init__(self, db):
        """绑定当前业务事务。"""
        self.db = db

    async def active_sender(
        self, *, uid: str, thread_id: str, run_id: str, worker_id: str, assistant_only: bool = False
    ) -> InboxSender | None:
        """只承认当前个人对话 worker 的有效 Run，拒绝收件导致自身再次投递。"""
        run = await AgentRunRepository(self.db).lock_run_for_user(run_id, uid)
        if run is None:
            return None
        query = active_personal_tool_run(uid=uid, thread_id=thread_id, run_id=run_id, worker_id=worker_id).with_only_columns(
            User.uid, User.username, AgentRun.turn_id
        )
        if assistant_only:
            # 只认本次 Run 消费的本人消息。收件后的自主唤醒无权代发，同轮后续本人追加的请求仍可发送。
            if await direct_origin(self.db, run) is None:
                return None
            query = query.join(Assistant, and_(Assistant.main_thread_id == Session.thread_id, Assistant.uid == User.uid)).where(
                Session.thread_id == thread_id, Session.app_id.is_(None)
            )
        else:
            originated_in_inbox = (
                select(AgentInput.id).where(AgentInput.turn_id == AgentRun.turn_id, AgentInput.source == "assistant_inbox").exists()
            )
            query = query.where(~originated_in_inbox)
        row = (await self.db.execute(query)).one_or_none()
        return InboxSender(*row) if row else None

    async def mail_requests(self, *, uid: str, thread_id: str, run_id: str) -> list[str]:
        """按本次已消费的本人 Input 分开回读原文，避免把同批其他输入当作引用信件的指示。"""
        query = (
            select(func.string_agg(Message.content, "\n"))
            .join(AgentInput, AgentInput.id == Message.source_input_id)
            .where(
                AgentInput.uid == uid,
                AgentInput.thread_id == thread_id,
                AgentInput.app_id.is_(None),
                AgentInput.source.in_(DIRECT_INPUT_SOURCES),
                AgentInput.status == "consumed",
                AgentInput.consumed_run_id == run_id,
                Message.run_id == run_id,
                Message.role == "user",
            )
            .group_by(AgentInput.id)
        )
        return list(await self.db.scalars(query))

    async def mail_origins(self, *, uid: str, thread_id: str, ids: set[str]) -> dict[str, MailOrigin]:
        """按引用核对本人来信的发件账号，不必读取原信内容。"""
        if not ids:
            return {}
        query = select(AgentInbox.id, AgentInbox.sender_uid, func.coalesce(AgentInbox.mail_root_id, AgentInbox.id)).where(
            AgentInbox.uid == uid,
            AgentInbox.thread_id == thread_id,
            AgentInbox.source == ASSISTANT_MAIL_SOURCE,
            AgentInbox.sender_uid.is_not(None),
            AgentInbox.id == any_(_values(AgentInbox.id, ids, "mail_ids")),
        )
        return {row.id: MailOrigin(*row) for row in await self.db.execute(query)}

    async def list_recipients(self, *, query: str, offset: int, limit: int) -> list[dict]:
        """全站人类账号的公开目录，仅取姓名、稳定账号与助理接收状态。"""
        can_receive = (
            select(Assistant.uid)
            .join(Session, Session.thread_id == Assistant.main_thread_id)
            .where(Assistant.uid == User.uid, Session.status.in_(("active", "archived")), Session.app_id.is_(None))
            .exists()
        )
        stmt = select(User.uid, User.username, can_receive.label("can_receive")).where(User.user_kind == "human", User.is_deleted == 0)
        if query:
            stmt = stmt.where(User.username.icontains(query, autoescape=True) | User.uid.icontains(query, autoescape=True))
        rows = await self.db.execute(stmt.order_by(User.id).offset(offset).limit(limit))
        return [dict(row) for row in rows.mappings()]

    async def receive(
        self,
        *,
        inbox_id: str,
        uid: str,
        thread_id: str,
        source: str,
        title: str,
        content: str,
        source_url: str | None = None,
        sender: InboxSender | None = None,
        reply_to: MailOrigin | None = None,
    ) -> AgentInbox:
        """同一来源的同一外部事件复用首份快照，不能改变归属。"""
        if (source == ASSISTANT_MAIL_SOURCE) != (sender is not None):
            raise StateConflictError("站内信来源与发件身份不匹配")
        if reply_to and (not sender or reply_to.sender_uid != uid):
            raise StateConflictError("回信目标与原件不匹配")
        parent_id = reply_to.id if reply_to else None
        root_id = reply_to.root_id if reply_to else None
        await self.db.execute(
            insert(AgentInbox)
            .values(
                id=inbox_id,
                uid=uid,
                thread_id=thread_id,
                source=source,
                title=title,
                content=content,
                source_url=source_url,
                sender_uid=sender.uid if sender else None,
                sender_name=sender.username if sender else None,
                reply_to_inbox_id=parent_id,
                mail_root_id=root_id,
                created_at=utc_now(),
            )
            .on_conflict_do_nothing(index_elements=[AgentInbox.id])
        )
        row = await self.db.get(AgentInbox, inbox_id)
        if (row.uid, row.thread_id, row.source) != (uid, thread_id, source):
            raise StateConflictError("收件事件归属冲突")
        if sender and (row.sender_uid, row.title, row.content, row.reply_to_inbox_id, row.mail_root_id) != (
            sender.uid,
            title,
            content,
            parent_id,
            root_id,
        ):
            raise StateConflictError("该次投递与已收到的站内信冲突")
        return row

    async def lock(self, inbox_id: str, *, uid: str, thread_id: str) -> AgentInbox | None:
        """取得 Inbox 锁时刷新旧读取，竞争者复用已提交的 Input 关联。"""
        return await self.db.scalar(
            select(AgentInbox)
            .where(AgentInbox.id == inbox_id, AgentInbox.uid == uid, AgentInbox.thread_id == thread_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def record_pending_receiver_error(self, first: AgentInbox, reason: str) -> None:
        """持会话锁记录本轮尚待检查的收件，保留此前逐项查明的错误。"""
        await self.db.execute(
            update(AgentInbox)
            .where(
                AgentInbox.uid == first.uid,
                AgentInbox.thread_id == first.thread_id,
                tuple_(AgentInbox.created_at, AgentInbox.id) >= (first.created_at, first.id),
                pending_inbox_delivery(),
                AgentInbox.delivery_error.is_distinct_from(reason),
            )
            .values(delivery_error=reason)
        )

    async def queue_blocked(self, receiver: Session) -> bool:
        """私聊收件时只读检查扫描条件，不能解除用户暂停或代为回答和审批。"""
        ready = await self.db.scalar(
            select(background_input_scan_condition(Session, allow_cooperation_wait=True)).where(
                Session.id == receiver.id, Session.uid == receiver.uid
            )
        )
        return not ready

    async def pending_batch(self, *, after: tuple[datetime, str] | None = None, deferred_threads: set[str] | None = None, limit: int = 100):
        """稳定分页所有待投递事实，阻塞项不占据后续页。"""
        query = (
            select(AgentInbox.id, AgentInbox.created_at, AgentInbox.thread_id)
            .join(Session, Session.thread_id == AgentInbox.thread_id)
            .join(User, User.uid == AgentInbox.uid)
            .where(
                User.is_deleted == 0,
                pending_inbox_delivery(),
                background_input_scan_condition(Session, allow_cooperation_wait=True),
                # 已解绑的待投递来信保留一次失败记录后停止补扫。
                or_(
                    AgentInbox.delivery_error.is_(None),
                    ~select(ChannelRoute.inbox_id)
                    .where(ChannelRoute.inbox_id == AgentInbox.id, ChannelRoute.binding_id.is_(None))
                    .exists(),
                ),
            )
        )
        if after is not None:
            query = query.where(tuple_(AgentInbox.created_at, AgentInbox.id) > after)
        if deferred_threads:
            excluded = bindparam("deferred_threads", list(deferred_threads), type_=ARRAY(AgentInbox.thread_id.type))
            query = query.where(AgentInbox.thread_id != all_(excluded))
        return list((await self.db.execute(query.order_by(AgentInbox.created_at, AgentInbox.id).limit(limit))).all())

    async def titles(self, *, uid: str, thread_id: str, inbox_ids: list[str]) -> dict[str, str]:
        """只返回当前助理主会话可访问的原件标题。"""
        if not inbox_ids:
            return {}
        query = select(AgentInbox.id, AgentInbox.title).where(
            AgentInbox.uid == uid,
            AgentInbox.thread_id == thread_id,
            AgentInbox.id == any_(_values(AgentInbox.id, inbox_ids, "title_ids")),
        )
        return dict((await self.db.execute(query)).all())

    async def overview(self, *, uid: str, thread_id: str) -> tuple[list[str], int]:
        """从本人历史收件投影可用来源及失败数量。"""
        query = self._events(uid, thread_id).with_only_columns(AgentInbox.source, func.count().filter(self._failure_stage().is_not(None)))
        groups = (await self.db.execute(query.group_by(AgentInbox.source).order_by(AgentInbox.source))).all()
        return [source for source, _ in groups], sum(failures for _, failures in groups)

    async def cursor_time(self, *, uid: str, thread_id: str, inbox_id: str) -> datetime | None:
        """游标只可定位本人当前主会话中的收件。"""
        return await self.db.scalar(
            select(AgentInbox.created_at).where(AgentInbox.uid == uid, AgentInbox.thread_id == thread_id, AgentInbox.id == inbox_id)
        )

    async def history(self, *, uid: str, thread_id: str, filters: InboxHistoryFilter, after: tuple[datetime, str] | None, limit: int):
        """按原件接收时间和编号稳定分页。"""
        subject = self._github_subject()
        followed = func.coalesce(subject == any_(_values(AgentInbox.source_url, filters.followed_subjects, "followed_subjects")), false())
        failure_stage = self._failure_stage()
        query = self._events(uid, thread_id).add_columns(
            subject.label("subject"), followed.label("followed"), failure_stage.label("failure_stage")
        )

        if filters.text:
            query = query.where(
                AgentInbox.title.icontains(filters.text, autoescape=True)
                | AgentInbox.content.icontains(filters.text, autoescape=True)
                | AgentInbox.sender_name.icontains(filters.text, autoescape=True)
                | AgentInbox.sender_uid.icontains(filters.text, autoescape=True)
            )
        if filters.source is not None:
            query = query.where(AgentInbox.source == filters.source)
        if filters.received_between is not None:
            start, end = filters.received_between
            query = query.where(AgentInbox.created_at >= start, AgentInbox.created_at < end)
        if filters.inbox_id is not None:
            query = query.where(AgentInbox.id == filters.inbox_id)
        if filters.relation is not None:
            query = query.where(self._matches_refs(subject, filters.relation))
        if filters.followed_only:
            query = query.where(followed)
        if filters.failed_only:
            query = query.where(failure_stage.is_not(None))
        if filters.group_mail:
            query = latest_mail_per_group(query)
        order = (AgentInbox.created_at, AgentInbox.id)
        if after is not None:
            query = query.where(tuple_(*order) < after)
        return list((await self.db.execute(query.order_by(*(key.desc() for key in order)).limit(limit))).all())

    async def published_replies(self, *, uid: str, thread_id: str, targets: list[tuple[str, str]]):
        """只读本页各原件对应轮次已公开的本人回复。"""
        if not targets:
            return []
        query = (
            select(
                AgentRun.external_id.label("inbox_id"),
                func.coalesce(Message.finished_at, Message.created_at).label("published_at"),
                Message.extra_metadata["public_items"]["output"]["output"].label("output"),
            )
            .select_from(AgentRun)
            .join(
                Message,
                and_(
                    Message.run_id == AgentRun.id,
                    Message.turn_id == AgentRun.turn_id,
                    Message.session_record_id == AgentRun.session_record_id,
                ),
            )
            .where(
                self._source_runs(uid=uid, thread_id=thread_id, targets=targets),
                published_send_condition(),
            )
            .order_by(Message.id.desc())
        )
        return list((await self.db.execute(query)).all())

    @staticmethod
    def _source_runs(*, uid: str, thread_id: str, targets: list[tuple[str, str]]):
        """只承认保留同封收件来源且属于其本人处理轮次的 Run。"""
        return and_(
            AgentRun.uid == uid,
            AgentRun.thread_id == thread_id,
            AgentRun.app_id.is_(None),
            or_(
                and_(AgentRun.source == "assistant_inbox", AgentRun.channel.in_(("inbox", "debug"))),
                and_(
                    AgentRun.source == "assistant_channel",
                    select(ChannelRoute.inbox_id)
                    .join(AgentInbox)
                    .where(
                        ChannelRoute.inbox_id == AgentRun.external_id,
                        AgentInbox.source == AgentRun.channel,
                        AgentInbox.uid == uid,
                        AgentInbox.thread_id == thread_id,
                    )
                    .exists(),
                ),
            ),
            AgentRun.origin_metadata["inbox_id"].as_string() == AgentRun.external_id,
            tuple_(AgentRun.external_id, AgentRun.turn_id).in_(targets),
        )

    @staticmethod
    def _events(uid: str, thread_id: str):
        """以本人原件的精确 Input/Turn 和指定 Run 读取过程状态。"""
        return (
            select(
                AgentInbox,
                AgentInput.status.label("input_status"),
                AgentTurn.id.label("turn_id"),
                AgentTurn.status.label("execution_status"),
                AgentTurn.waitpoint["kind"].as_string().label("waiting_for"),
                AgentTurn.current_run_id,
                AgentTurn.result_run_id,
                AgentRun.status.label("run_status"),
                AgentRun.error_message.label("execution_error"),
            )
            .outerjoin(
                AgentInput,
                and_(
                    AgentInput.id == AgentInbox.input_id,
                    AgentInput.thread_id == thread_id,
                    AgentInput.uid == uid,
                    AgentInput.app_id.is_(None),
                ),
            )
            .outerjoin(
                AgentTurn,
                and_(
                    AgentTurn.id == AgentInput.turn_id, AgentTurn.thread_id == thread_id, AgentTurn.uid == uid, AgentTurn.app_id.is_(None)
                ),
            )
            .outerjoin(
                AgentRun,
                and_(
                    AgentRun.id == func.coalesce(AgentTurn.result_run_id, AgentTurn.current_run_id),
                    AgentRun.turn_id == AgentTurn.id,
                    AgentRun.thread_id == thread_id,
                    AgentRun.uid == uid,
                    AgentRun.app_id.is_(None),
                ),
            )
            .where(AgentInbox.uid == uid, AgentInbox.thread_id == thread_id)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _failure_stage():
        """成功绑定前的投递错误与执行失败各自归属。"""
        return case(
            (or_(AgentTurn.status == "failed", AgentRun.status == "failed"), "execution"),
            (and_(pending_inbox_delivery(), AgentInbox.delivery_error.is_not(None)), "delivery"),
        )

    @staticmethod
    def _github_subject():
        """仅从 GitHub 收件保存的外部原文地址识别共同讨论主题。"""
        url = func.lower(AgentInbox.source_url)
        pattern = r"^https://github[.]com/([a-z0-9-]+/(?!(?:[.]{1,2})/)[a-z0-9_.-]+)/(?:issues|pull)/([1-9][0-9]{0,18})(?:#issuecomment-[1-9][0-9]*)?$"
        return case((and_(AgentInbox.source == "github", url.op("~")(pattern)), func.regexp_replace(url, pattern, r"github:\1#\2")))

    @staticmethod
    def _matches_refs(subject, refs: InboxReferenceFilter):
        """将文件的直接收件、精确输入或共同主题引用匹配到数据库原件。"""
        return or_(
            AgentInbox.id == any_(_values(AgentInbox.id, refs.inbox_ids, "related_inbox_ids")),
            func.coalesce(AgentInput.id == any_(_values(AgentInput.id, refs.input_ids, "related_input_ids")), false()),
            func.coalesce(subject == any_(_values(AgentInbox.source_url, refs.github_subjects, "related_github_refs")), false()),
        )


def _values(column, values, name: str):
    """文件引用量较大时仍用单个 PostgreSQL 数组参数。"""
    return bindparam(name, list(values), type_=ARRAY(column.type))
