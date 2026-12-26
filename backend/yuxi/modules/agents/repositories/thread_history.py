"""会话历史的访问范围、定位和原始行查询。"""

from sqlalchemy import Row, and_, case, func, join, null, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from yuxi.modules.agents.deliveries import read_published_delivery
from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.persistence_policies import (
    history_session_condition,
    published_delivery_condition,
    published_delivery_text,
)
from yuxi.modules.agents.repositories.input import cooperation_dispatch_condition
from yuxi.modules.agents.repositories.messages import (
    MESSAGE_SEARCH_EXCLUDED_TYPES,
    MESSAGE_SEARCH_ROLES,
    message_content_search_condition,
    state_proven_model_tool_call_condition,
)
from yuxi.modules.agents.scope import ActorScope

_DIALOGUE_EXCLUDED_TYPES = (*MESSAGE_SEARCH_EXCLUDED_TYPES, "resume", "tool_call")


def _dialogue_condition():
    """搜索和读取共用正文范围，命中的消息可用同一 ID 回读。"""
    return and_(
        or_(Message.message_type.is_(None), Message.message_type.notin_(_DIALOGUE_EXCLUDED_TYPES)),
        or_(
            Message.role == "user",
            and_(func.trim(Message.content) != "", Message.extra_metadata["tool_calls"][0].as_string().is_(None)),
        ),
    )


class ThreadHistoryRepository:
    """只返回已按用户与消息可见性筛选的持久行。"""

    def __init__(self, db: AsyncSession):
        """绑定查询事务。"""
        self.db = db

    async def search(self, *, uid: str, app_id: str | None, query: str, limit: int) -> list:
        """搜索当前作用域内活跃会话的对话正文。"""
        scope = [Session.uid == str(uid), Session.app_id == app_id, Session.status == "active"]
        # 普通会话不需要展开助理交付 JSON，查询始终在同一用户与 APP 范围内。
        has_managed_session = await self.db.scalar(select(select(Session.id).where(*scope, history_session_condition()).exists()))
        statement = self._message_select(include_deliveries=has_managed_session)
        ordered = statement.where(
            *scope,
            message_content_search_condition(query, statement.selected_columns.content),
        ).order_by(Message.created_at.desc(), Message.id.desc())
        return await self._visible_rows(ordered, limit)

    async def recent_assistant_dialogue(self, *, uid: str, thread_id: str, exclude_turn_id: str, limit: int) -> list:
        """读取本助理线程此前的用户文字与成功公开发送文字。"""
        statement = self._message_select(include_deliveries=True, assistant_dialogue_only=True)
        # 收件与人工消息均使用消费时写入的来源；旧消息可保存字符串或省略来源。
        origin = Message.extra_metadata["input_source"]
        source = func.coalesce(origin["source"].as_string(), origin.as_string())
        ordered = statement.where(
            Session.uid == str(uid),
            Session.status == "active",
            Session.thread_id == thread_id,
            Message.turn_id.is_distinct_from(exclude_turn_id),
            Message.message_type.is_distinct_from("resume"),
            or_(Message.role != "user", source.is_(None), source.in_(DIRECT_INPUT_SOURCES)),
            func.btrim(statement.selected_columns.content) != "",
        ).order_by(Message.created_at.desc(), Message.id.desc())
        # 新 Turn 只检查近期候选，跳过损坏交付时不向更早的对话补位。
        rows = await self._visible_rows(ordered.limit(limit), limit)
        rows.reverse()
        return rows

    async def read(
        self,
        *,
        uid: str,
        app_id: str | None,
        thread_id: str,
        message_id: int | None,
        task: Row | None,
        limit: int,
        include_tools: bool,
    ):
        """按可信作用域读会话或指定轮次，先筛选对话再取窗口。"""
        statuses = ("active", "archived") if task is not None else ("active",)
        session_result = await self.db.execute(
            select(Session.id, Session.thread_id, Session.title, history_session_condition().label("managed")).where(
                Session.thread_id == str(thread_id),
                Session.uid == str(uid),
                Session.app_id == app_id,
                Session.status.in_(statuses),
            )
        )
        agent_session = session_result.one_or_none()
        if agent_session is None:
            raise ValueError("历史线程不存在或不可见")

        scope_conditions = [Message.session_record_id == agent_session.id]
        final_message_id = None
        if task is not None:
            if task.session_record_id != agent_session.id:
                raise ValueError("任务不存在或不属于可读会话")
            if task.turn_id is None:
                if message_id is not None:
                    raise ValueError("任务尚无可定位的消息")
                return agent_session, []
            scope_conditions.append(Message.turn_id == task.turn_id)
            if message_id is None and limit == 1:
                # 尚无正式答复时不把本轮输入或中间消息当作最终结果。
                if task.message_id is None:
                    return agent_session, []
                final_message_id = task.message_id

        query = self._message_select(include_deliveries=agent_session.managed, include_tools=include_tools).where(*scope_conditions)
        if final_message_id is not None:
            rows = (await self.db.execute(query.where(Message.id == final_message_id, Message.role == "assistant"))).all()
        elif message_id is None:
            rows = await self._visible_rows(query.order_by(Message.created_at.desc(), Message.id.desc()), limit)
            rows.reverse()
        else:
            rows = await self._read_window(query, anchor_id=message_id, limit=limit)

        return agent_session, rows

    async def proven_tool_message_ids(self, *, session_record_id: int, turn_ids: list[str], limit: int) -> list[int]:
        """为已授权轮次查找有执行证据的工具调用，即使正文窗口只含最终答复。"""
        query = (
            select(Message.id)
            .where(
                Message.session_record_id == session_record_id,
                Message.turn_id.in_(turn_ids),
                Message.role == "assistant",
                state_proven_model_tool_call_condition(),
            )
            .order_by(Message.id.desc())
            .limit(limit)
        )
        return list(await self.db.scalars(query))

    async def task_row(self, scope: ActorScope, *, input_id: str | None = None, turn_id: str | None = None):
        """按 Input 或 Turn 读取一项授权结果，归档会话仍可查。"""
        if input_id is not None:
            query = self._input_result_query(scope).where(AgentInput.id == input_id)
        else:
            first_input = (
                select(AgentInput.id)
                .join(AgentRun, AgentRun.id == AgentInput.consumed_run_id)
                .where(AgentInput.turn_id == AgentTurn.id)
                .order_by(AgentRun.execution_seq, AgentInput.received_seq)
                .limit(1)
                .correlate(AgentTurn)
                .scalar_subquery()
            )
            turns = join(Session, AgentTurn, AgentTurn.thread_id == Session.thread_id).outerjoin(AgentInput, AgentInput.id == first_input)
            query = self._task_result_query(scope, turns).where(AgentTurn.id == turn_id)
        return (await self.db.execute(query)).first()

    async def dispatched_task_rows(self, caller: Session, *, source_turn_id: str, reported_result_keys: list[str]):
        """按派发顺序读取本轮交给其他会话且尚未报告的工作。"""
        source = aliased(AgentRun)
        result_key = func.coalesce("turn:" + AgentInput.turn_id, "input:" + AgentInput.id)
        query = (
            self._input_result_query(ActorScope(uid=caller.uid, app_id=caller.app_id))
            .join(source, cooperation_dispatch_condition(source))
            .where(
                source.turn_id == source_turn_id,
                source.session_record_id == caller.id,
                source.uid == caller.uid,
                source.app_id == caller.app_id,
                Session.thread_id != caller.thread_id,
                result_key.not_in(reported_result_keys),
            )
            .order_by(AgentInput.received_seq)
        )
        return (await self.db.execute(query)).all()

    def _input_result_query(self, scope: ActorScope):
        """保留仍在排队、尚无 Turn 的 Input。"""
        inputs = join(Session, AgentInput, AgentInput.thread_id == Session.thread_id).outerjoin(
            AgentTurn, and_(AgentTurn.id == AgentInput.turn_id, AgentTurn.thread_id == Session.thread_id)
        )
        return self._task_result_query(scope, inputs)

    def _task_result_query(self, scope: ActorScope, tasks):
        """限定会话可见范围，结果正文只取自 Turn 指定的 Run。"""
        return (
            select(
                Session.id.label("session_record_id"),
                Session.thread_id,
                AgentInput.id.label("input_id"),
                AgentInput.status.label("input_status"),
                AgentTurn.id.label("turn_id"),
                AgentTurn.status.label("turn_status"),
                AgentRun.id.label("run_id"),
                AgentRun.error_type,
                AgentRun.error_message,
                Message.id.label("message_id"),
                Message.turn_id.label("message_turn_id"),
                Message.run_id.label("message_run_id"),
                Message.session_record_id.label("message_session_record_id"),
                Message.content.label("output"),
            )
            .select_from(tasks)
            .outerjoin(AgentRun, AgentRun.id == func.coalesce(AgentTurn.result_run_id, AgentTurn.current_run_id))
            .outerjoin(Message, (Message.id == AgentRun.output_message_id) & (AgentRun.id == AgentTurn.result_run_id))
            .where(
                Session.uid == scope.uid,
                Session.app_id == scope.app_id,
                Session.status.in_(("active", "archived")),
                or_(AgentTurn.id.is_(None), and_(AgentTurn.uid == scope.uid, AgentTurn.app_id == scope.app_id)),
            )
        )

    async def _read_window(self, query, *, anchor_id: int, limit: int) -> list:
        """读取含指定消息的有界前后窗口，窗口沿用同一访问条件。"""
        before_query = query.where(Message.id <= anchor_id).order_by(Message.id.desc())
        before = await self._visible_rows(before_query, (limit + 1) // 2)
        if not before or before[0].id != anchor_id:
            raise ValueError("历史消息不存在或不属于该线程")
        before.reverse()
        remaining = limit - len(before)
        if remaining:
            before.extend(await self._visible_rows(query.where(Message.id > anchor_id).order_by(Message.id.asc()), remaining))
        return before

    async def _visible_rows(self, statement, limit: int) -> list:
        """按有界批次读取，只有用户可见的完整交付才能占据正文名额。"""
        rows = []
        candidates = await self.db.stream(statement.execution_options(yield_per=limit))
        try:
            async for row in candidates:
                if row.content is None or (
                    row.delivery is not None and (read_published_delivery(row.delivery) is None or not row.content.strip())
                ):
                    continue
                rows.append(row)
                if len(rows) == limit:
                    break
        finally:
            await candidates.close()
        return rows

    @staticmethod
    def _message_select(*, include_deliveries: bool, include_tools: bool = False, assistant_dialogue_only: bool = False):
        """在搜索与分页前投影助理已交付的正文，普通会话沿用对话范围。"""
        managed = history_session_condition()
        dialogue = _dialogue_condition()
        if include_tools:
            dialogue = or_(dialogue, state_proven_model_tool_call_condition())
        ordinary = and_(~managed, Message.role.in_(MESSAGE_SEARCH_ROLES), dialogue)
        fields = (
            Session.thread_id,
            Session.title,
            Message.id,
            Message.turn_id,
            Message.message_type,
            Message.extra_metadata["input_source"].label("input_source"),
        )
        if not include_deliveries:
            return (
                select(*fields, Message.role, Message.content, null().label("delivery"))
                .join(Session, Session.id == Message.session_record_id)
                .where(ordinary)
            )
        visible_type = or_(Message.message_type.is_(None), Message.message_type.notin_(MESSAGE_SEARCH_EXCLUDED_TYPES))
        visible = or_(and_(Message.role == "user", visible_type), published_delivery_condition())
        if not assistant_dialogue_only:
            visible = or_(ordinary, and_(managed, visible))
        return (
            select(
                *fields,
                case((Message.role == "tool", "assistant"), else_=Message.role).label("role"),
                case((Message.role == "tool", published_delivery_text()), else_=Message.content).label("content"),
                # 回传原始工具 JSON，让交付解析器跳过坏记录，避免整页先在 ORM 解码时失败。
                case((Message.role == "tool", Message.extra_metadata["public_items"]["output"]["output"].as_string())).label("delivery"),
            )
            .join(Session, Session.id == Message.session_record_id)
            .where(visible)
        )
