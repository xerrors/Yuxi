"""调度器登记投递，worker 收到通知后尝试领取 Run。"""

from datetime import timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.runs import AgentRun, AgentRunDispatch
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn


class AgentRunDispatchRepository:
    """用 Run 行锁分配检查机会，锁内不访问 Redis。"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_due_ids(self) -> list[str]:
        """未投递或旧版没有投递记录的 Run 也要参与恢复。"""
        query = (
            _pending_runs()
            .outerjoin(AgentRunDispatch, AgentRunDispatch.run_id == AgentRun.id)
            .where(or_(AgentRunDispatch.run_id.is_(None), AgentRunDispatch.next_check_at <= func.now()))
            .order_by(AgentRun.execution_seq)
        )
        return list(await self.db.scalars(query))

    async def reserve(self, run_id: str, *, interval: timedelta) -> tuple[AgentRunDispatch | None, bool]:
        """独占本轮检查。返回投递记录和是否需要查队列，首次投递和入队结果未知时免查。"""
        locked = _pending_runs().where(AgentRun.id == run_id).with_for_update(of=AgentRun, key_share=True, skip_locked=True)
        now = await self.db.scalar(locked.with_only_columns(func.now(), maintain_column_froms=True))
        if now is None:
            return None, False
        record = await self.db.get(AgentRunDispatch, run_id, with_for_update=True)
        if record is not None and record.next_check_at > now:
            return None, False
        check_previous = record is not None and record.last_error_type is None
        if record is None:
            record = AgentRunDispatch(run_id=run_id, attempt=1)
            self.db.add(record)
        record.next_check_at = now + interval
        record.last_error_type = None
        return record, check_previous

    async def retry(self, record: AgentRunDispatch, *, interval: timedelta) -> AgentRunDispatch | None:
        """检查结束时确认原 Run 仍待领取，登记下一次通知。"""
        return await self.db.scalar(
            update(AgentRunDispatch)
            .where(_reserved(record))
            .where(_pending_runs().where(AgentRun.id == record.run_id).exists())
            .values(attempt=record.attempt + 1, next_check_at=func.now() + interval)
            .returning(AgentRunDispatch)
        )

    async def clear_for_redispatch(self, run_id: str) -> None:
        """调用方持有 Run 行锁。通知已送达，等待名额或清理的时间不计入补发次数。"""
        await self.db.execute(delete(AgentRunDispatch).where(AgentRunDispatch.run_id == run_id))

    async def still_pending(self, record: AgentRunDispatch) -> bool:
        """结算前确认当前投递仍未领取，拒绝迟到检查或已经失效的会话。"""
        current = _pending_runs().join(AgentRunDispatch, AgentRunDispatch.run_id == AgentRun.id).where(_reserved(record))
        return await self.db.scalar(current.with_for_update(of=AgentRunDispatch)) is not None

    async def record_failure(self, record: AgentRunDispatch, error: Exception) -> None:
        """首投失败可在下一轮重试，补发失败保留已登记的检查时间。"""
        statement = update(AgentRunDispatch).where(_reserved(record)).values(last_error_type=type(error).__name__[:64])
        if record.attempt == 1:
            statement = statement.values(next_check_at=func.now())
        await self.db.execute(statement)


def _pending_runs():
    """首次投递和恢复只接受活跃会话当前 Turn 下待领取的 Run。"""
    return (
        select(AgentRun.id)
        .join(AgentTurn, AgentTurn.id == AgentRun.turn_id)
        .join(Session, Session.thread_id == AgentRun.thread_id)
        .where(
            AgentRun.status == "pending",
            AgentTurn.current_run_id == AgentRun.id,
            AgentTurn.status == "running",
            AgentTurn.thread_id == AgentRun.thread_id,
            AgentTurn.uid == AgentRun.uid,
            AgentTurn.app_id.is_not_distinct_from(AgentRun.app_id),
            Session.status == "active",
            Session.uid == AgentRun.uid,
            Session.app_id.is_not_distinct_from(AgentRun.app_id),
            Session.agent_id == AgentRun.agent_slug,
        )
    )


def _reserved(record: AgentRunDispatch):
    """检查时间和编号共同标识本轮登记，丢弃过期检查的结果。"""
    return and_(
        AgentRunDispatch.run_id == record.run_id,
        AgentRunDispatch.attempt == record.attempt,
        AgentRunDispatch.next_check_at == record.next_check_at,
    )
