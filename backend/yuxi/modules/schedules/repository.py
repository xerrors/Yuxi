"""用户 Agent 定时任务的 PostgreSQL 访问边界。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from yuxi.modules.agents.models.inputs import AgentInput, AgentInputReceipt
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.identity.models import User
from yuxi.modules.schedules.models import (
    CHECK_OCCURRENCE_STATUSES,
    REGISTERED_OCCURRENCE_STATUSES,
    ScheduledAgentJob,
    ScheduledAgentRun,
    scheduled_display_trigger,
    scheduled_execution_status,
    scheduled_occurrence_phase,
    scheduled_occurrence_source,
)
from yuxi.shared.datetime import format_utc_datetime, utc_now


class ScheduledAgentRepository:
    """读写用户拥有的定时任务和触发记录。"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_jobs(
        self, uid: str, *, agent_session: Session | None = None, limit: int | None = None, offset: int = 0
    ) -> list[ScheduledAgentJob]:
        """按创建顺序列出可见定义，个人工具进一步限定项目和智能体。"""
        stmt = self._visible_jobs(uid, agent_session).order_by(ScheduledAgentJob.created_at.desc(), ScheduledAgentJob.id.desc())
        return list((await self.db.scalars(stmt.limit(limit).offset(offset))).all())

    async def get_tool_caller(self, *, uid: str, thread_id: str, run_id: str, worker_id: str, lock: bool = False):
        """从持久执行身份读取个人范围；提交前在取得 Run 锁后重新检查。"""
        if lock:
            await self.db.scalar(select(AgentRun.id).where(AgentRun.id == run_id).with_for_update())
        return (
            await self.db.execute(
                select(User, Session, AgentRun.turn_id)
                .select_from(AgentRun)
                .join(Session, Session.id == AgentRun.session_record_id)
                .join(User, User.uid == AgentRun.uid)
                .where(
                    AgentRun.id == run_id,
                    AgentRun.uid == uid,
                    AgentRun.thread_id == thread_id,
                    AgentRun.status == "running",
                    AgentRun.worker_id == worker_id,
                    AgentRun.worker_id.is_not(None),
                    AgentRun.lease_expires_at > func.clock_timestamp(),
                    AgentRun.app_id.is_(None),
                    AgentRun.api_key_id.is_(None),
                    Session.uid == uid,
                    Session.app_id.is_(None),
                    Session.status == "active",
                    Session.agent_id == AgentRun.agent_slug,
                    User.is_deleted == 0,
                    User.user_kind == "human",
                    User.department_id.is_not(None),
                )
            )
        ).one_or_none()

    async def get_job(
        self,
        job_id: str,
        uid: str,
        *,
        lock: bool = False,
        agent_session: Session | None = None,
    ) -> ScheduledAgentJob | None:
        stmt = self._visible_jobs(uid, agent_session).where(ScheduledAgentJob.id == job_id)
        if lock:
            stmt = stmt.with_for_update()
        return await self.db.scalar(stmt)

    def _visible_jobs(self, uid: str, agent_session: Session | None):
        """列表、详情和写操作共用同一任务可见范围。"""
        stmt = select(ScheduledAgentJob).where(ScheduledAgentJob.uid == str(uid), ScheduledAgentJob.deleted_at.is_(None))
        if agent_session is not None:
            stmt = stmt.where(
                ScheduledAgentJob.project_id == agent_session.project_id, ScheduledAgentJob.agent_slug == agent_session.agent_id
            )
        return stmt

    async def lock_creation_owner(self, uid: str) -> User | None:
        """串行确认同用户的创建请求，并与账号删除后的任务清理互斥。"""
        return await self.db.scalar(
            select(User)
            .where(User.uid == uid, User.is_deleted == 0)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )

    async def get_job_by_creation_request(
        self,
        uid: str,
        request_id: str,
    ) -> ScheduledAgentJob | None:
        """按用户作用域读取幂等创建结果，包括已软删除任务。"""
        return await self.db.scalar(
            select(ScheduledAgentJob).where(
                ScheduledAgentJob.uid == str(uid),
                ScheduledAgentJob.creation_request_id == request_id,
            )
        )

    async def add_job(self, job: ScheduledAgentJob) -> ScheduledAgentJob:
        self.db.add(job)
        await self.db.flush()
        return job

    async def list_run_history(
        self, job_id: str, uid: str, *, limit: int, offset: int, kind: str = "all"
    ) -> tuple[list[tuple[ScheduledAgentRun, AgentInput | None, AgentTurn | None, AgentRun | None]], int]:
        """在任务归属边界内分页读取全部触发记录和当前执行事实。"""
        conditions = (
            ScheduledAgentRun.job_id == job_id,
            ScheduledAgentJob.uid == str(uid),
            ScheduledAgentJob.deleted_at.is_(None),
            *_history_conditions(kind),
        )
        total = await self.db.scalar(
            select(func.count(ScheduledAgentRun.id))
            .join(ScheduledAgentJob, ScheduledAgentJob.id == ScheduledAgentRun.job_id)
            .where(*conditions)
        )
        result = await self.db.execute(
            select(ScheduledAgentRun, AgentInput, AgentTurn, AgentRun)
            .join(ScheduledAgentJob, ScheduledAgentJob.id == ScheduledAgentRun.job_id)
            .outerjoin(AgentInput, AgentInput.id == ScheduledAgentRun.input_id)
            .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
            .outerjoin(AgentRun, AgentRun.id == AgentTurn.current_run_id)
            .where(*conditions)
            .order_by(ScheduledAgentRun.scheduled_for.desc(), ScheduledAgentRun.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.all()), int(total or 0)

    async def recent_run_summaries(self, uid: str, session: Session, job_id: str | None, limit: int, *, kind: str = "all") -> list[dict]:
        """只投影同一可见范围内的运行摘要和本次结果消息位置。"""
        job, occurrence = ScheduledAgentJob, ScheduledAgentRun
        result_run = aliased(AgentRun)
        query = (
            select(
                job.id.label("job_id"),
                occurrence.session_title.label("name"),
                occurrence.id.label("occurrence_id"),
                occurrence.scheduled_for,
                occurrence.trigger,
                occurrence.occurrence_key,
                occurrence.status.label("occurrence_status"),
                AgentInput.status.label("input_status"),
                AgentTurn.status.label("turn_status"),
                AgentRun.status.label("run_status"),
                AgentInput.thread_id,
                AgentInput.id.label("input_id"),
                AgentInput.turn_id,
                result_run.output_message_id.label("message_id"),
            )
            .select_from(occurrence)
            .join(job, job.id == occurrence.job_id)
            .outerjoin(AgentInput, AgentInput.id == occurrence.input_id)
            .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
            .outerjoin(AgentRun, AgentRun.id == AgentTurn.current_run_id)
            .outerjoin(result_run, result_run.id == AgentTurn.result_run_id)
            .where(
                job.uid == uid,
                job.deleted_at.is_(None),
                job.project_id == session.project_id,
                job.agent_slug == session.agent_id,
                occurrence.project_id == session.project_id,
                occurrence.agent_slug == session.agent_id,
                *_history_conditions(kind),
            )
            .order_by(occurrence.scheduled_for.desc(), occurrence.id.desc())
            .limit(limit)
        )
        if job_id is not None:
            query = query.where(job.id == job_id)
        rows = (await self.db.execute(query)).mappings()
        summaries = []
        for row in rows:
            summaries.append(
                {
                    "job_id": row.job_id,
                    "name": row.name,
                    "occurrence_id": row.occurrence_id,
                    "scheduled_for": format_utc_datetime(row.scheduled_for),
                    "trigger": scheduled_display_trigger(row.trigger, row.occurrence_key),
                    "source": scheduled_occurrence_source(row.trigger),
                    "phase": scheduled_occurrence_phase(row.occurrence_status, row.trigger, row.occurrence_key),
                    "status": scheduled_execution_status(row.occurrence_status, row.input_status, row.turn_status, row.run_status),
                    "thread_id": row.thread_id,
                    "input_id": row.input_id,
                    "turn_id": row.turn_id,
                    "message_id": row.message_id,
                }
            )
        return summaries

    async def lock_dispatch(self, run_id: str) -> tuple[User, ScheduledAgentJob, ScheduledAgentRun] | None:
        """与账号删除使用相同的父子锁顺序，软删除的任务也能恢复回执。"""
        owner = (
            await self.db.execute(
                select(User, ScheduledAgentJob.id)
                .join(ScheduledAgentJob, ScheduledAgentJob.uid == User.uid)
                .join(ScheduledAgentRun, ScheduledAgentRun.job_id == ScheduledAgentJob.id)
                .where(ScheduledAgentRun.id == run_id)
                .with_for_update(read=True, key_share=True, of=User)
            )
        ).one_or_none()
        if owner is None:
            return None
        user, job_id = owner
        job = await self.db.get(ScheduledAgentJob, job_id, with_for_update=True)
        record = await self.db.get(ScheduledAgentRun, run_id, with_for_update=True)
        if job is None or record is None:
            return None
        return user, job, record

    async def accepted_input_id(self, record: ScheduledAgentRun) -> str | None:
        """按触发身份核对真实接收回执，区分复用会话里的每一次输入。"""
        return await self.db.scalar(
            select(AgentInput.id)
            .join(AgentInputReceipt, AgentInputReceipt.input_id == AgentInput.id)
            .join(ScheduledAgentJob, ScheduledAgentJob.uid == AgentInputReceipt.uid)
            .where(
                ScheduledAgentJob.id == record.job_id,
                AgentInputReceipt.thread_id == record.thread_id,
                AgentInputReceipt.app_id.is_(None),
                AgentInputReceipt.idempotency_key == record.id,
                AgentInput.thread_id == record.thread_id,
                AgentInput.uid == ScheduledAgentJob.uid,
                AgentInput.app_id.is_(None),
                AgentInput.source == "scheduled_agent",
                AgentInput.external_id == record.id,
            )
        )

    async def has_submitted_thread(self, record: ScheduledAgentRun) -> bool:
        """只有同任务已接收过输入的会话才能追加后续触发。"""
        return bool(
            await self.db.scalar(
                select(
                    select(ScheduledAgentRun.id)
                    .where(
                        ScheduledAgentRun.job_id == record.job_id,
                        ScheduledAgentRun.thread_id == record.thread_id,
                        ScheduledAgentRun.status == "submitted",
                    )
                    .exists()
                )
            )
        )

    async def get_execution(self, input_id: str) -> tuple[AgentInput | None, AgentTurn | None, AgentRun | None]:
        """读取定时输入及其当前顶层执行段。"""
        row = (
            await self.db.execute(
                select(AgentInput, AgentTurn, AgentRun)
                .select_from(AgentInput)
                .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
                .outerjoin(AgentRun, AgentRun.id == AgentTurn.current_run_id)
                .where(AgentInput.id == input_id)
            )
        ).one_or_none()
        return row if row else (None, None, None)

    async def claim_due_job(self, *, now: datetime) -> ScheduledAgentJob | None:
        """锁定活动用户的一个到期任务；触发事实由 service 在同一事务内创建。"""
        return await self.db.scalar(
            select(ScheduledAgentJob)
            .join(User, User.uid == ScheduledAgentJob.uid)
            .where(
                User.is_deleted == 0,
                ScheduledAgentJob.enabled.is_(True),
                ScheduledAgentJob.deleted_at.is_(None),
                ScheduledAgentJob.next_run_at <= now,
                or_(ScheduledAgentJob.ends_at.is_(None), ScheduledAgentJob.ends_at > now),
                or_(ScheduledAgentJob.max_trigger_count.is_(None), ScheduledAgentJob.trigger_count < ScheduledAgentJob.max_trigger_count),
            )
            .order_by(ScheduledAgentJob.next_run_at.asc(), ScheduledAgentJob.id.asc())
            .with_for_update(skip_locked=True, of=ScheduledAgentJob)
            .limit(1)
        )

    async def has_active_run(self, job_id: str) -> bool:
        """按 Input/Turn 事实判断任务是否已有未结束工作。"""
        run_id = await self.db.scalar(
            select(ScheduledAgentRun.id)
            .outerjoin(AgentInput, AgentInput.id == ScheduledAgentRun.input_id)
            .outerjoin(AgentTurn, AgentTurn.id == AgentInput.turn_id)
            .where(
                ScheduledAgentRun.job_id == job_id,
                or_(
                    ScheduledAgentRun.status.in_(("checking", "dispatching")),
                    and_(
                        ScheduledAgentRun.status == "submitted",
                        or_(
                            AgentInput.id.is_(None),
                            AgentInput.status == "pending",
                            and_(
                                AgentInput.status == "consumed",
                                or_(
                                    AgentTurn.id.is_(None),
                                    AgentTurn.status.in_(("running", "waiting", "cancelling")),
                                ),
                            ),
                        ),
                    ),
                ),
            )
            .limit(1)
        )
        return run_id is not None

    async def has_occurrence(self, job_id: str, key: str) -> bool:
        """在计划行锁下核对已登记的外部事件身份。"""
        return bool(
            await self.db.scalar(
                select(ScheduledAgentRun.id).where(ScheduledAgentRun.job_id == job_id, ScheduledAgentRun.occurrence_key == key)
            )
        )

    async def add_run(self, run: ScheduledAgentRun) -> ScheduledAgentRun:
        """新增执行记录并 flush。"""
        self.db.add(run)
        await self.db.flush()
        return run

    async def get_run(self, run_id: str) -> ScheduledAgentRun | None:
        """按稳定 ID 读取一次触发意图。"""
        return await self.db.get(ScheduledAgentRun, run_id)

    async def list_dispatching_runs(self, *, now: datetime, before: datetime, limit: int = 100) -> list[ScheduledAgentRun]:
        """按到期顺序补做首次提交和暂缓重试，阻塞任务让出早期批次名额。"""
        result = await self.db.execute(
            select(ScheduledAgentRun)
            .where(
                ScheduledAgentRun.status == "dispatching",
                or_(
                    and_(ScheduledAgentRun.retry_after.is_(None), ScheduledAgentRun.created_at <= before),
                    ScheduledAgentRun.retry_after <= now,
                ),
            )
            .order_by(func.coalesce(ScheduledAgentRun.retry_after, ScheduledAgentRun.created_at), ScheduledAgentRun.id)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def cancel_automatic_checks(self, job_id: str, *, include_manual: bool = False) -> None:
        """计划锁内撤销未登记触发的检查，即使随后恢复计划也不重启旧检查。"""
        statement = update(ScheduledAgentRun).where(ScheduledAgentRun.job_id == job_id, ScheduledAgentRun.status == "checking")
        if not include_manual:
            statement = statement.where(ScheduledAgentRun.trigger == "scheduled")
        await self.db.execute(statement.values(status="check_cancelling", error_message="计划已暂停或删除"))

    async def delete_job(self, job: ScheduledAgentJob) -> None:
        """软删除任务，保留执行记录。"""
        job.enabled = False
        job.deleted_at = utc_now()
        job.updated_at = job.deleted_at
        await self.db.flush()


async def delete_user_schedules(db: AsyncSession, *, uid: str) -> None:
    """账号删除事务移除其任务定义，历史由外键级联清理。"""
    await db.execute(delete(ScheduledAgentJob).where(ScheduledAgentJob.uid == uid))


def scheduled_check_owner(connect, job_id: str, owner: str, script_digest: str) -> str | None:
    """在执行器入口复核作业租约和当前仍可执行的计划检查。"""
    with connect() as connection:
        row = connection.execute(
            """
            SELECT users.uid
            FROM background_jobs AS job
            JOIN users ON users.uid = job.payload->>'uid'
            JOIN scheduled_agent_runs AS occurrence ON occurrence.id = job.payload->>'run_id'
            JOIN scheduled_agent_jobs AS plan ON plan.id = occurrence.job_id AND plan.uid = users.uid
            WHERE job.id = %s AND job.worker_id = %s AND job.type = 'scheduled_script_check'
              AND job.status = 'running' AND job.cancel_requested = 0
              AND job.lease_expires_at > CURRENT_TIMESTAMP AND users.is_deleted = 0
              AND job.started_at + job.timeout_seconds * INTERVAL '1 second' > CURRENT_TIMESTAMP
              AND occurrence.status = 'checking' AND plan.deleted_at IS NULL
              AND plan.check_script_path = job.payload->>'path'
              AND plan.check_script_digest = job.payload->>'digest' AND plan.check_script_digest = %s
              AND (plan.max_trigger_count IS NULL OR plan.trigger_count < plan.max_trigger_count)
              AND (occurrence.trigger = 'manual' OR (plan.enabled AND (plan.ends_at IS NULL OR plan.ends_at > CURRENT_TIMESTAMP)))
            """,
            (job_id, owner, script_digest),
        ).fetchone()
    return row["uid"] if row else None


def _history_conditions(kind: str) -> tuple:
    """页面和工具在分页前按同一组事实筛选历史。"""
    if kind == "all":
        return ()
    run = ScheduledAgentRun
    if kind == "check":
        return (run.status.in_(CHECK_OCCURRENCE_STATUSES),)
    return (or_(run.status.in_(REGISTERED_OCCURRENCE_STATUSES), run.trigger == "script", run.occurrence_key.startswith("script:")),)
