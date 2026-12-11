"""协作树、消息与执行容量的 PostgreSQL 查询。"""

from sqlalchemy import and_, func, join, or_, select, text
from sqlalchemy.orm import aliased, defer

from yuxi.modules.agents.models.cooperation import CooperationEvent, CooperationRuntime
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AGENT_RUN_TERMINAL_STATUSES, AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.runtime_locks import cooperation_lock_key
from yuxi.modules.system.options import system_options


class CooperationRepository:
    """在 owning transaction 中维护协作事实。"""

    def __init__(self, db):
        """绑定调用方事务。"""
        self.db = db

    async def resolve(self, caller: Session, target: str) -> Session | None:
        """稳定 ID 在用户与 APP 内寻址，路径只在当前树内解析。"""
        return await self.db.scalar(
            select(Session).where(
                Session.uid == caller.uid,
                Session.app_id == caller.app_id,
                Session.status == "active",
                or_(
                    Session.thread_id == target,
                    and_(Session.tree_root_thread_id == caller.tree_root_thread_id, Session.cooperation_path == target),
                ),
            )
        )

    async def has_unfinished_execution(self, caller: Session) -> bool:
        """检查授权整树的执行与清理责任，待消费输入不阻止用户恢复。"""
        members = select(Session.thread_id).where(
            Session.tree_root_thread_id == caller.tree_root_thread_id,
            Session.uid == caller.uid,
            Session.app_id == caller.app_id,
        )
        active_turn = (
            select(AgentTurn.id)
            .where(AgentTurn.thread_id.in_(members), AgentTurn.status.in_(("running", "waiting", "cancelling")))
            .exists()
        )
        active_run = (
            select(AgentRun.id)
            .where(
                AgentRun.thread_id.in_(members),
                or_(AgentRun.status.notin_(AGENT_RUN_TERMINAL_STATUSES), AgentRun.runtime_cleanup_pending.is_(True)),
            )
            .exists()
        )
        return bool(await self.db.scalar(select(or_(active_turn, active_run))))

    async def directory(self, caller: Session, *, all_projects: bool = False, offset: int = 0) -> list:
        """按授权范围读取会话及最新轮次，历史页在数据库中限量。"""
        latest_turn_id = (
            select(AgentTurn.id)
            .where(AgentTurn.thread_id == Session.thread_id)
            .order_by(AgentTurn.created_at.desc(), AgentTurn.id.desc())
            .limit(1)
            .correlate(Session)
            .scalar_subquery()
        )
        query = (
            select(Session, AgentTurn)
            .outerjoin(AgentTurn, AgentTurn.id == latest_turn_id)
            .options(defer(Session.config_snapshot), defer(Session.extra_metadata))
            .where(Session.uid == caller.uid, Session.app_id == caller.app_id, Session.status != "deleted")
            .order_by(Session.updated_at.desc(), Session.thread_id.desc())
        )
        if all_projects:
            query = query.limit(10).offset(offset)
        else:
            query = query.where(Session.project_id == caller.project_id)
        return list((await self.db.execute(query)).all())

    async def summary(self, caller: Session) -> list:
        """批量读取整树协作状态，不加载 checkpoint 或结果正文。"""
        members = list(
            (
                await self.db.scalars(
                    select(Session)
                    .options(defer(Session.config_snapshot), defer(Session.extra_metadata))
                    .where(
                        Session.tree_root_thread_id == caller.tree_root_thread_id,
                        Session.uid == caller.uid,
                        Session.app_id == caller.app_id,
                        Session.status != "deleted",
                    )
                )
            ).all()
        )
        if not members:
            return []
        members = order_tree_members(members)
        ids = [member.thread_id for member in members]
        turns = {
            turn.thread_id: turn
            for turn in (
                await self.db.scalars(
                    select(AgentTurn)
                    .where(AgentTurn.thread_id.in_(ids))
                    .distinct(AgentTurn.thread_id)
                    .order_by(AgentTurn.thread_id, AgentTurn.created_at.desc(), AgentTurn.id.desc())
                )
            ).all()
        }
        run_ids = [turn.current_run_id for turn in turns.values() if turn.current_run_id]
        runs = dict((await self.db.execute(select(AgentRun.id, AgentRun.status).where(AgentRun.id.in_(run_ids)))).all()) if run_ids else {}
        pending = set(
            (
                await self.db.scalars(
                    select(AgentInput.thread_id).where(AgentInput.thread_id.in_(ids), AgentInput.status == "pending").distinct()
                )
            ).all()
        )
        rows = []
        for member in members:
            turn = turns.get(member.thread_id)
            run_status = runs.get(turn.current_run_id) if turn else None
            rows.append((member, turn, run_status, member.thread_id in pending))
        return rows

    async def task_row(self, caller: Session, *, input_id: str | None = None, turn_id: str | None = None):
        """按 Input 或 Turn 读取一项授权结果，归档会话仍可查。"""
        if input_id:
            query = self._input_result_query(caller).where(AgentInput.id == input_id)
        else:
            turns = join(Session, AgentTurn, AgentTurn.thread_id == Session.thread_id).outerjoin(
                AgentInput, (AgentInput.turn_id == AgentTurn.id) & (AgentInput.kind == "follow_up")
            )
            query = self._task_result_query(caller, turns).where(AgentTurn.id == turn_id)
        return (await self.db.execute(query)).first()

    async def dispatched_task_rows(self, caller: Session, *, source_turn_id: str, reported_result_keys: list[str]):
        """按派发顺序读取本轮交给其他会话且尚未报告的工作。"""
        source = aliased(AgentRun)
        result_key = func.coalesce("turn:" + AgentInput.turn_id, "input:" + AgentInput.id)
        query = (
            self._input_result_query(caller)
            .join(source, source.id == AgentInput.origin_metadata["created_by_run_id"].as_string())
            .where(
                source.turn_id == source_turn_id,
                source.session_record_id == caller.id,
                source.uid == caller.uid,
                source.app_id == caller.app_id,
                AgentInput.source == "cooperation",
                AgentInput.uid == caller.uid,
                AgentInput.app_id == caller.app_id,
                Session.thread_id != caller.thread_id,
                result_key.not_in(reported_result_keys),
            )
            .order_by(AgentInput.received_seq)
        )
        return (await self.db.execute(query)).all()

    def _input_result_query(self, caller: Session):
        """保留仍在排队、尚无 Turn 的 Input。"""
        inputs = join(Session, AgentInput, AgentInput.thread_id == Session.thread_id).outerjoin(
            AgentTurn, AgentTurn.id == AgentInput.turn_id
        )
        return self._task_result_query(caller, inputs)

    def _task_result_query(self, caller: Session, tasks):
        """限定会话可见范围，结果正文只取自 Turn 指定的 Run。"""
        return (
            select(
                Session.id.label("session_record_id"),
                Session.thread_id.label("session_id"),
                AgentInput.id.label("input_id"),
                AgentInput.status.label("input_status"),
                AgentTurn.id.label("turn_id"),
                AgentTurn.status.label("turn_status"),
                AgentTurn.current_run_id,
                AgentTurn.result_run_id,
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
            .where(Session.uid == caller.uid, Session.app_id == caller.app_id, Session.status != "deleted")
        )

    async def append(
        self,
        *,
        sender: Session,
        recipient: Session,
        key: str,
        kind: str,
        content: str = "",
        run_id: str | None = None,
        turn_id: str | None = None,
        payload: dict | None = None,
    ) -> CooperationEvent:
        """按用户与 APP 串行发布，跨树 cursor 不越过未提交事件。"""
        if (sender.uid, sender.app_id) != (
            recipient.uid,
            recipient.app_id,
        ):
            raise ValueError("协作消息必须处于同一用户与 APP 授权范围")
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"cooperation-events:{sender.uid}:{sender.app_id or ''}"},
        )
        query = select(CooperationEvent).where(
            CooperationEvent.sender_thread_id == sender.thread_id,
            CooperationEvent.idempotency_key == key,
        )
        if kind != "message":
            query = query.where(CooperationEvent.recipient_thread_id == recipient.thread_id)
        existing = await self.db.scalar(query)
        if existing is not None:
            if (
                existing.sender_thread_id,
                existing.recipient_thread_id,
                existing.kind,
                existing.content,
                existing.payload,
            ) != (
                sender.thread_id,
                recipient.thread_id,
                kind,
                content,
                payload or {},
            ):
                raise ValueError("协作幂等键已用于不同内容")
            return existing
        event = CooperationEvent(
            tree_root_thread_id=recipient.tree_root_thread_id,
            sender_thread_id=sender.thread_id,
            recipient_thread_id=recipient.thread_id,
            source_run_id=run_id,
            turn_id=turn_id,
            kind=kind,
            content=content,
            payload=payload or {},
            idempotency_key=key,
        )
        self.db.add(event)
        await self.db.flush()
        return event

    async def lock_tool_receipt(self, run: AgentRun, target: Session, key: str) -> AgentInputReceipt | None:
        """按来源工具调用串行重放，不能更换目标制造第二次副作用。"""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"cooperation-call:{key}"},
        )
        receipt = await self.db.scalar(
            select(AgentInputReceipt).where(
                AgentInputReceipt.uid == run.uid,
                AgentInputReceipt.app_id == run.app_id,
                AgentInputReceipt.idempotency_key == key,
            )
        )
        if receipt is not None and receipt.thread_id != target.thread_id:
            raise ValueError("协作幂等键的目标 Session 已变化")
        return receipt

    async def mailbox(self, caller: Session, *, after: int = 0) -> list[CooperationEvent]:
        """顺序读取收件箱，确保唤醒会话的首条显式消息进入模型上下文。"""
        page_size = 100
        query = self._mailbox_query(caller, after=after).order_by(CooperationEvent.id)
        events = list((await self.db.scalars(query.limit(page_size))).all())
        if len(events) < page_size or any(event.kind == "message" for event in events):
            return events

        # 状态通知可能占满首屏。顺序补读到首条消息，避免游标越过中间事件。
        through = await self.first_unread_message_id(caller, after=events[-1].id)
        if through is not None:
            remainder = query.where(CooperationEvent.id > events[-1].id, CooperationEvent.id <= through)
            events.extend((await self.db.scalars(remainder)).all())
        return events

    async def first_unread_message_id(self, caller: Session, *, after: int) -> int | None:
        """找到下一条定向消息。状态广播不触发会话恢复。"""
        query = self._mailbox_query(caller, after=after).with_only_columns(CooperationEvent.id)
        return await self.db.scalar(query.where(CooperationEvent.kind == "message").order_by(CooperationEvent.id).limit(1))

    def _mailbox_query(self, caller: Session, *, after: int):
        """模型消费和唤醒检查使用同一收件人范围。"""
        return select(CooperationEvent).where(
            CooperationEvent.tree_root_thread_id == caller.tree_root_thread_id,
            CooperationEvent.recipient_thread_id == caller.thread_id,
            CooperationEvent.id > after,
        )

    async def claim_execution_slot(self, run: AgentRun) -> bool:
        """在树级锁内检查真实执行租约；取消收尾同样占容量。"""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": cooperation_lock_key(run.runtime_scope_id)},
        )
        runtime = await self.db.get(CooperationRuntime, run.runtime_scope_id)
        if runtime is not None and runtime.stopped:
            return False
        active = await self.db.scalar(
            select(func.count())
            .select_from(AgentRun)
            .where(
                AgentRun.runtime_scope_id == run.runtime_scope_id,
                AgentRun.uid == run.uid,
                AgentRun.app_id == run.app_id,
                AgentRun.status.in_(("running", "cancel_requested")),
                AgentRun.worker_id.is_not(None),
            )
        )
        if active >= (await system_options.get(self.db))["max_cooperation_concurrency"]:
            return False
        from sqlalchemy.dialects.postgresql import insert

        await self.db.execute(
            insert(CooperationRuntime)
            .values(tree_root_thread_id=run.runtime_scope_id, stopped=False)
            .on_conflict_do_nothing(index_elements=[CooperationRuntime.tree_root_thread_id])
        )
        return True


def order_tree_members(members: list[Session]) -> list[Session]:
    """从根开始按 parent 关系先序遍历；兄弟按名称排序，路径字符序不得决定层级。"""
    children: dict[str | None, list[Session]] = {}
    for member in members:
        children.setdefault(member.parent_thread_id, []).append(member)
    for siblings in children.values():
        siblings.sort(key=lambda member: member.cooperation_name)
    ordered = []
    pending = [member for member in members if member.parent_thread_id is None]
    while pending:
        member = pending.pop()
        ordered.append(member)
        pending.extend(reversed(children.get(member.thread_id, [])))
    if len(ordered) != len(members):
        raise ValueError("协作树成员无法从根会话完整遍历")
    return ordered
