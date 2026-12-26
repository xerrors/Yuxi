"""协作树、调用回执与执行容量的 PostgreSQL 查询。"""

from itertools import batched

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import defer

from yuxi.modules.agents.models.cooperation import CooperationRuntime
from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AGENT_RUN_TERMINAL_STATUSES, AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.persistence_policies import hidden_session_condition, managed_agent_condition
from yuxi.modules.system.options import system_options


class CooperationRepository:
    """在 owning transaction 中维护协作事实。"""

    def __init__(self, db):
        """绑定调用方事务。"""
        self.db = db

    async def active_thread(self, caller: Session, thread_id: str) -> Session | None:
        """仅按稳定 ID 查找同用户、同 APP 的活跃会话。"""
        return await self.db.scalar(
            select(Session).where(
                Session.thread_id == thread_id, Session.uid == caller.uid, Session.app_id == caller.app_id, Session.status == "active"
            )
        )

    async def child_depth(self, parent: Session) -> int:
        """从父会话回溯到根。祖先数量即新成员深度，UNION 防止异常环路无限递归。"""
        if parent.parent_thread_id is None:
            return 1
        nodes = select(Session.thread_id, Session.parent_thread_id).where(
            Session.uid == parent.uid, Session.app_id == parent.app_id, Session.tree_root_thread_id == parent.tree_root_thread_id
        )
        chain = nodes.where(Session.thread_id == parent.thread_id).cte(recursive=True)
        chain = chain.union(nodes.join(chain, Session.thread_id == chain.c.parent_thread_id))
        ids = list(await self.db.scalars(select(chain.c.thread_id)))
        if parent.tree_root_thread_id not in ids:
            raise ValueError("协作会话的父级链路不完整")
        return len(ids)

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
            .where(
                Session.uid == caller.uid,
                Session.app_id == caller.app_id,
                Session.status != "deleted",
                ~hidden_session_condition(),
            )
            .order_by(Session.updated_at.desc(), Session.thread_id.desc())
        )
        if all_projects:
            query = query.limit(10).offset(offset)
        else:
            query = query.where(Session.project_id == caller.project_id)
        return list((await self.db.execute(query)).all())

    async def summary(self, caller: Session, *, delegated: bool = False, active_only: bool = False) -> list:
        """批量读取整树协作状态，不加载 checkpoint 或结果正文。"""
        query = (
            select(Session)
            .options(defer(Session.config_snapshot), defer(Session.extra_metadata))
            .where(
                Session.uid == caller.uid,
                Session.app_id == caller.app_id,
                Session.status != "deleted",
            )
        )
        if delegated:
            # 根与成员各自复核目录和主体；独立 root 的创建来源不扩展为递归任务关系。
            roots = (
                select(Session.thread_id, Session.created_at, Session.id)
                .where(
                    Session.parent_thread_id.is_(None),
                    Session.tree_root_thread_id == Session.thread_id,
                    Session.uid == caller.uid,
                    Session.app_id == caller.app_id,
                    Session.status != "deleted",
                    ~hidden_session_condition(),
                    ~managed_agent_condition(Session.agent_id),
                    Session.created_by_run_id.in_(
                        select(AgentRun.id).where(
                            AgentRun.thread_id == caller.thread_id,
                            AgentRun.uid == caller.uid,
                            AgentRun.app_id == caller.app_id,
                        )
                    ),
                )
                .subquery()
            )
            # 即使活跃筛选只留下后代，整棵树的位置仍按直属根的创建顺序确定。
            query = (
                query.join(roots, Session.tree_root_thread_id == roots.c.thread_id)
                .where(~managed_agent_condition(Session.agent_id))
                .order_by(roots.c.created_at.asc().nulls_first(), roots.c.id)
            )
        else:
            query = query.where(Session.tree_root_thread_id == caller.tree_root_thread_id)
        if active_only:
            # 空闲助理页仍观察后代等待与排队，历史成员不参与周期状态汇总。
            active_threads = select(AgentTurn.thread_id).where(AgentTurn.status.in_(("running", "waiting", "cancelling")))
            queued_threads = select(AgentInput.thread_id).where(AgentInput.status == "pending")
            query = query.where(Session.thread_id.in_(active_threads.union_all(queued_threads)))
        members = list((await self.db.scalars(query)).all())
        if not members:
            return []
        if delegated:
            trees = {}
            for member in members:
                trees.setdefault(member.tree_root_thread_id, []).append(member)
            members = [member for tree in trees.values() for member in order_tree_members(tree, allow_hidden_parents=True)]
        else:
            members = order_tree_members(members)
        # 最新轮次、队列和会话各绑定一次 ID，每批保持在 asyncpg 的 32767 参数限制内。
        turns = AgentTurnRepository(self.db)
        rows = []
        for batch in batched(members, 10_000):
            views = await turns.list_current_views(thread_ids=[member.thread_id for member in batch], uid=caller.uid, app_id=caller.app_id)
            for member in batch:
                turn, run, pending = views[member.thread_id]
                rows.append((member, turn, run.status if run else None, pending > 0))
        return rows

    async def task_rows(
        self,
        caller: Session,
        *,
        input_ids: list[str] | None = None,
        turn_id: str | None = None,
        include_output: bool = True,
        include_waitpoint_kind: bool = False,
    ):
        """一次读取精确任务事实，按用途选择正文或等待类型，归档成员仍可读取历史。"""
        query = select(
            Session.id.label("session_record_id"),
            Session.thread_id.label("session_id"),
            AgentInput.id.label("input_id"),
            AgentInput.status.label("input_status"),
            AgentTurn.id.label("turn_id"),
            AgentTurn.status.label("turn_status"),
            AgentTurn.current_run_id,
            AgentTurn.result_run_id,
            AgentRun.id.label("run_id"),
            AgentRun.status.label("run_status"),
            AgentRun.error_type,
            AgentRun.error_message,
            Message.id.label("message_id"),
            Message.turn_id.label("message_turn_id"),
            Message.run_id.label("message_run_id"),
            Message.session_record_id.label("message_session_record_id"),
        ).select_from(Session)
        if include_output:
            query = query.add_columns(Message.content.label("output"), AgentTurn.waitpoint)
        if include_waitpoint_kind:
            query = query.add_columns(AgentTurn.waitpoint["kind"].as_string().label("waitpoint_kind"))
        if input_ids is not None:
            query = (
                query.join(AgentInput, AgentInput.thread_id == Session.thread_id)
                .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
                .where(AgentInput.id.in_(input_ids))
            )
        else:
            query = (
                query.join(AgentTurn, AgentTurn.thread_id == Session.thread_id)
                .outerjoin(AgentInput, (AgentInput.turn_id == AgentTurn.id) & (AgentInput.kind == "follow_up"))
                .where(AgentTurn.id == turn_id)
            )
        query = (
            query.outerjoin(AgentRun, AgentRun.id == func.coalesce(AgentTurn.result_run_id, AgentTurn.current_run_id))
            .outerjoin(Message, (Message.id == AgentRun.output_message_id) & (AgentRun.id == AgentTurn.result_run_id))
            .where(
                Session.uid == caller.uid,
                Session.app_id == caller.app_id,
                Session.status != "deleted",
            )
        )
        return list((await self.db.execute(query)).all())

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

    async def is_tree_stopped(self, root_id: str) -> bool:
        """直接读取停止标记，避免复用加锁前的缓存。没有记录表示未停止。"""
        return bool(await self.db.scalar(select(CooperationRuntime.stopped).where(CooperationRuntime.tree_root_thread_id == root_id)))

    async def lock_tree(self, root_id: str) -> None:
        """按根会话串行处理执行名额、停止与等待恢复，锁随事务释放。"""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"cooperation:{root_id}"},
        )

    async def claim_execution_slot(self, run: AgentRun) -> bool:
        """在树级锁内检查真实执行租约；取消收尾同样占容量。"""
        await self.lock_tree(run.runtime_scope_id)
        if await self.is_tree_stopped(run.runtime_scope_id):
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
        return active < (await system_options.get(self.db))["max_cooperation_concurrency"]


def order_tree_members(members: list[Session], *, allow_hidden_parents: bool = False) -> list[Session]:
    """先序遍历成员；列表过滤后的父节点缺席不阻止子节点展示。"""
    children: dict[str | None, list[Session]] = {}
    for member in members:
        children.setdefault(member.parent_thread_id, []).append(member)
    for siblings in children.values():
        siblings.sort(key=lambda member: member.id)
    ordered = []
    member_ids = {member.thread_id for member in members}
    pending = [
        member
        for member in members
        if member.parent_thread_id is None or (allow_hidden_parents and member.parent_thread_id not in member_ids)
    ]
    while pending:
        member = pending.pop()
        ordered.append(member)
        pending.extend(reversed(children.get(member.thread_id, [])))
    if len(ordered) != len(members):
        raise ValueError("协作树成员无法从根会话完整遍历")
    return ordered
