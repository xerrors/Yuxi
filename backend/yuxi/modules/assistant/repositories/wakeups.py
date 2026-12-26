"""唤醒意图与精确目标的持久查询。"""

from datetime import datetime, timedelta
from itertools import batched

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.orm import aliased

from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.input import cooperation_dispatch_condition
from yuxi.modules.agents.repositories.sessions import background_input_scan_condition
from yuxi.modules.agents.models.wakeups import SessionWakeup
from yuxi.modules.assistant.models.wakeups import AUTONOMOUS_WAKEUP_KINDS, GITHUB_WATCH_FIELDS


class SessionWakeupRepository:
    """调用方拥有主会话锁与提交边界。"""

    def __init__(self, db):
        """使用当前业务事务。"""
        self.db = db

    async def find_call(self, thread_id: str, idempotency_key: str):
        """按 Turn 识别重放，保留首次预约和已取消状态。"""
        return await self.db.scalar(
            select(SessionWakeup).where(
                SessionWakeup.thread_id == thread_id,
                SessionWakeup.idempotency_key == idempotency_key,
            )
        )

    async def lock(self, wakeup_id: str, caller: Session):
        """在完整主体范围锁定预约。"""
        return await self.db.scalar(
            select(SessionWakeup)
            .where(
                SessionWakeup.id == wakeup_id,
                SessionWakeup.thread_id == caller.thread_id,
                SessionWakeup.uid == caller.uid,
                SessionWakeup.app_id == caller.app_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def list_for_thread(self, thread_id: str, *, limit: int = 100):
        """优先返回未结束安排，再有界返回历史，运行状态仍由 Input 和 Turn 派生。"""
        result = await self.db.execute(
            select(SessionWakeup, AgentInput.status, AgentTurn.id, AgentTurn.status)
            .outerjoin(
                AgentInput,
                and_(
                    AgentInput.id == SessionWakeup.input_id,
                    AgentInput.thread_id == SessionWakeup.thread_id,
                    AgentInput.uid == SessionWakeup.uid,
                    AgentInput.app_id.is_not_distinct_from(SessionWakeup.app_id),
                ),
            )
            .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
            .where(SessionWakeup.thread_id == thread_id, SessionWakeup.kind.in_(AUTONOMOUS_WAKEUP_KINDS))
            .order_by(case((_open_wakeup_condition(), 0), else_=1), SessionWakeup.created_at.desc())
            .limit(limit)
        )
        return list(result.all())

    async def open_target(self, thread_id: str, target_input_id: str):
        """自动回报已有安排或已结算时，不再为同一委派登记手工跟进。"""
        return await self.db.scalar(
            select(SessionWakeup)
            .outerjoin(AgentInput, AgentInput.id == SessionWakeup.input_id)
            .where(
                SessionWakeup.thread_id == thread_id,
                SessionWakeup.target_input_id == target_input_id,
                or_(
                    SessionWakeup.status == "pending",
                    and_(SessionWakeup.status == "submitted", AgentInput.status == "pending"),
                    and_(SessionWakeup.kind == "delegation_report", SessionWakeup.status.in_(("submitted", "skipped"))),
                ),
            )
            .order_by(SessionWakeup.created_at.desc())
            .limit(1)
        )

    async def report_attentions(self, parent: SessionWakeup, waitpoint_ids: list[str] | None = None):
        """锁定可撤回的派发和本轮等待证据，调用方已持有主会话与父回报锁。"""
        relevant = AgentInput.status == "pending"
        if waitpoint_ids:
            relevant = or_(relevant, SessionWakeup.observation["waitpoint_id"].as_string().in_(waitpoint_ids))
        # 根可能因其他结果短暂恢复运行。已入队的子问题按原等待点单独核实，不能随根一起撤回。
        evidence = SessionWakeup.observation
        still_waiting = (
            select(AgentTurn.id)
            .join(Session, Session.thread_id == AgentTurn.thread_id)
            .where(
                AgentTurn.id == evidence["target_turn_id"].as_string(),
                AgentTurn.thread_id == evidence["target_thread_id"].as_string(),
                AgentTurn.uid == parent.uid,
                AgentTurn.app_id == parent.app_id,
                Session.uid == parent.uid,
                Session.app_id == parent.app_id,
                Session.status == "active",
                AgentTurn.status == "waiting",
                AgentTurn.waitpoint["run_id"].as_string() == AgentTurn.current_run_id,
                AgentTurn.waitpoint["kind"].as_string() == evidence["waitpoint_kind"].as_string(),
                AgentTurn.waitpoint["id"].as_string() == evidence["waitpoint_id"].as_string(),
            )
            .correlate(SessionWakeup)
            .exists()
        )
        return (
            await self.db.execute(
                select(SessionWakeup, AgentInput, still_waiting.label("still_waiting"))
                .join(AgentInput, AgentInput.id == SessionWakeup.input_id)
                .where(
                    SessionWakeup.thread_id == parent.thread_id,
                    SessionWakeup.uid == parent.uid,
                    SessionWakeup.app_id == parent.app_id,
                    SessionWakeup.kind == "delegation_attention",
                    SessionWakeup.condition_data["report_wakeup_id"].as_string() == parent.id,
                    AgentInput.thread_id == parent.thread_id,
                    AgentInput.uid == parent.uid,
                    AgentInput.app_id == parent.app_id,
                    AgentInput.source == "assistant_wakeup",
                    AgentInput.external_id == SessionWakeup.id,
                    relevant,
                )
                .order_by(SessionWakeup.id)
                .with_for_update(of=(SessionWakeup, AgentInput))
                .execution_options(populate_existing=True)
            )
        ).all()

    async def delegation_human_waits(self, parent: SessionWakeup, root_turn_id: str) -> list[dict]:
        """从原委派轮次沿持久等待关系查找人工节点，循环及重复依赖只读取一次。"""
        pending, visited = {root_turn_id}, set()
        human = []
        while pending:
            current = pending - visited
            if not current:
                break
            visited.update(current)
            pending = set()
            for batch in batched(sorted(current), 1000):
                rows = await self.db.execute(
                    select(AgentTurn.id, AgentTurn.thread_id, AgentTurn.status, AgentTurn.waitpoint, AgentTurn.current_run_id)
                    .join(Session, Session.thread_id == AgentTurn.thread_id)
                    .where(
                        AgentTurn.id.in_(batch),
                        AgentTurn.status.in_(("waiting", "running")),
                        AgentTurn.uid == parent.uid,
                        AgentTurn.app_id == parent.app_id,
                        Session.uid == parent.uid,
                        Session.app_id == parent.app_id,
                        Session.status == "active",
                        Session.thread_id != parent.thread_id,
                    )
                )
                dispatched_waits: dict[str, list[set[str]]] = {}
                for row in rows:
                    if row.status == "running":
                        # 已被依赖的在途节点也可能派发了更深的人工待办。
                        dispatched_waits[row.id] = [set()]
                        continue
                    point = row.waitpoint
                    if not isinstance(point, dict) or not row.current_run_id or point.get("run_id") != row.current_run_id:
                        continue
                    kind, waitpoint_id = point.get("kind"), point.get("id")
                    if kind in ("answer", "approval") and isinstance(waitpoint_id, str) and waitpoint_id:
                        human.append(
                            {
                                "target_thread_id": row.thread_id,
                                "target_turn_id": row.id,
                                "waitpoint_id": waitpoint_id,
                                "waitpoint_kind": kind,
                            }
                        )
                        dispatched_waits[row.id] = [set()]
                    if kind == "cooperation":
                        waits = point.get("waits")
                        for entry in waits if isinstance(waits, list) else ():
                            if not isinstance(entry, dict):
                                continue
                            target, result_keys = entry.get("target_turn_id"), entry.get("reported_result_keys")
                            if isinstance(target, str) and target:
                                pending.add(target)
                            elif isinstance(result_keys, list) and all(isinstance(key, str) for key in result_keys):
                                dispatched_waits.setdefault(row.id, []).append(set(result_keys))
                if dispatched_waits:
                    pending.update(await self._waiting_dispatched_turns(parent, dispatched_waits))
        return sorted(human, key=lambda point: (point["target_thread_id"], point["target_turn_id"]))

    async def _waiting_dispatched_turns(self, parent: SessionWakeup, wait_by_turn: dict[str, list[set[str]]]) -> set[str]:
        """限制为等待来源轮次真实派发且尚未返回给该等待工具的工作。"""
        rows = await self.db.execute(
            select(AgentRun.turn_id.label("source_turn_id"), AgentInput.turn_id.label("target_turn_id"))
            .select_from(AgentRun)
            .join(AgentInput, cooperation_dispatch_condition(AgentRun))
            .where(
                AgentRun.turn_id.in_(wait_by_turn),
                AgentRun.uid == parent.uid,
                AgentRun.app_id == parent.app_id,
                AgentInput.status == "consumed",
                AgentInput.turn_id.is_not(None),
                AgentInput.thread_id != AgentRun.thread_id,
            )
        )
        return {
            row.target_turn_id for row in rows if any(f"turn:{row.target_turn_id}" not in keys for keys in wait_by_turn[row.source_turn_id])
        }

    async def open_github_watch(self, caller: Session, condition: dict):
        """同一事项、资源、条件共享一个活跃预约，会话锁保护检查和登记。"""
        return await self.db.scalar(
            select(SessionWakeup)
            .outerjoin(AgentInput, AgentInput.id == SessionWakeup.input_id)
            .where(
                SessionWakeup.thread_id == caller.thread_id,
                SessionWakeup.uid == caller.uid,
                SessionWakeup.app_id == caller.app_id,
                SessionWakeup.kind == "github_watch",
                # 交付去向是预约约束，不改变所监听的条件。
                *(SessionWakeup.condition_data[key].as_string() == condition[key] for key in GITHUB_WATCH_FIELDS),
                or_(SessionWakeup.status == "pending", and_(SessionWakeup.status == "submitted", AgentInput.status == "pending")),
            )
        )

    async def autonomous_counts(self, thread_id: str, now):
        """取消不返还创建额度；会话锁串行化检查与登记。"""
        return (
            await self.db.execute(
                select(
                    func.count().filter(SessionWakeup.status == "pending"),
                    func.count().filter(SessionWakeup.created_at >= now - timedelta(days=1)),
                ).where(SessionWakeup.thread_id == thread_id, SessionWakeup.kind.in_(AUTONOMOUS_WAKEUP_KINDS))
            )
        ).one()

    async def affected_delegations(self, *, turn_id: str | None, input_id: str | None) -> list[str]:
        """只定位发生变更的委派或同树中正在等待的委派根。是否满足条件由派发事务复核。"""
        statement = (
            select(SessionWakeup.id)
            .join(AgentInput, AgentInput.id == SessionWakeup.target_input_id)
            .where(
                SessionWakeup.kind == "delegation_report",
                SessionWakeup.status == "pending",
                SessionWakeup.app_id.is_(None),
                AgentInput.uid == SessionWakeup.uid,
                AgentInput.app_id.is_(None),
            )
        )
        if input_id is not None:
            statement = statement.where(AgentInput.id == input_id)
        elif turn_id is not None:
            changed = aliased(AgentTurn)
            statement = (
                statement.join(AgentTurn, AgentTurn.id == AgentInput.turn_id)
                .join(changed, and_(changed.id == turn_id, changed.uid == AgentInput.uid, changed.app_id.is_(None)))
                .join(Session, Session.thread_id == changed.thread_id)
                .where(
                    or_(
                        AgentTurn.id == changed.id,
                        and_(AgentTurn.status == "waiting", AgentTurn.thread_id == Session.tree_root_thread_id),
                    )
                )
            )
        else:
            return []
        return list(await self.db.scalars(statement.order_by(SessionWakeup.due_at, SessionWakeup.id)))

    async def due_batch(self, now, *, after: tuple[datetime, str] | None = None, limit: int = 100):
        """按稳定顺序分页扫描就绪预约，游标不依赖上一批记录继续存在。"""
        receiver = aliased(Session)
        # 根自身的问题没有变化，先前派发的后代仍可能刚进入人工等待。
        child = aliased(AgentTurn)
        active_dispatch = (
            select(AgentRun.id)
            .join(AgentInput, cooperation_dispatch_condition(AgentRun))
            .join(child, child.id == AgentInput.turn_id)
            .where(
                AgentRun.turn_id == AgentTurn.id,
                AgentInput.status == "consumed",
                AgentInput.thread_id != AgentRun.thread_id,
                child.status.in_(("running", "waiting")),
            )
            .correlate(AgentTurn)
            .exists()
        )
        result = await self.db.execute(
            select(SessionWakeup.id, SessionWakeup.due_at)
            .join(receiver, receiver.thread_id == SessionWakeup.thread_id)
            .outerjoin(AgentInput, AgentInput.id == SessionWakeup.target_input_id)
            .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
            .outerjoin(Session, Session.thread_id == AgentInput.thread_id)
            .where(
                SessionWakeup.status == "pending",
                SessionWakeup.kind.in_(("input_terminal", "delegation_report")),
                *([tuple_(SessionWakeup.due_at, SessionWakeup.id) > after] if after is not None else []),
                background_input_scan_condition(receiver, allow_cooperation_wait=False),
                or_(
                    and_(SessionWakeup.kind == "input_terminal", SessionWakeup.due_at <= now),
                    AgentInput.status == "cancelled",
                    AgentTurn.status.in_(("completed", "failed", "cancelled")),
                    Session.status == "deleted",
                    and_(
                        SessionWakeup.kind == "delegation_report",
                        or_(
                            and_(
                                AgentTurn.status == "waiting",
                                or_(
                                    AgentTurn.waitpoint["kind"].as_string() == "cooperation",
                                    and_(
                                        AgentTurn.waitpoint["kind"].as_string().in_(("answer", "approval")),
                                        AgentTurn.waitpoint["id"].as_string().is_not(None),
                                        or_(
                                            AgentTurn.waitpoint["id"]
                                            .as_string()
                                            .is_distinct_from(SessionWakeup.observation["waitpoint_id"].as_string()),
                                            SessionWakeup.observation["nested_attention"].as_boolean().is_(True),
                                            active_dispatch,
                                        ),
                                    ),
                                ),
                            ),
                            and_(
                                AgentTurn.status != "waiting",
                                SessionWakeup.observation["active_attention"].as_boolean().is_(True),
                            ),
                        ),
                    ),
                ),
            )
            .order_by(SessionWakeup.due_at, SessionWakeup.id)
            .limit(limit)
        )
        return list(result.all())

    async def due_github_watches(self, now: datetime, *, limit: int):
        """只挑选当前可投递的到期跟进，网络查询前释放数据库连接。"""
        result = await self.db.execute(
            select(SessionWakeup.id, SessionWakeup.uid, SessionWakeup.due_at, SessionWakeup.condition_data)
            .join(Session, Session.thread_id == SessionWakeup.thread_id)
            .where(
                SessionWakeup.status == "pending",
                SessionWakeup.kind == "github_watch",
                SessionWakeup.due_at <= now,
                background_input_scan_condition(Session, allow_cooperation_wait=False),
            )
            .order_by(SessionWakeup.due_at, SessionWakeup.id)
            .limit(limit)
        )
        return list(result.all())


def _open_wakeup_condition():
    """待触发、待消费及执行中的预约优先展示。"""
    return or_(
        SessionWakeup.status == "pending",
        and_(
            SessionWakeup.status == "submitted",
            or_(AgentInput.status == "pending", AgentTurn.status.in_(("running", "waiting", "cancelling"))),
        ),
    )
