"""业务 PostgreSQL 映射。"""

from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.shared.datetime import format_utc_datetime, utc_now

SCHEDULE_TARGETS = ("new", "new_once", "this_session")


class ScheduledAgentJob(Base):
    """用户自建 Agent 定时任务。"""

    __tablename__ = "scheduled_agent_jobs"
    __table_args__ = (
        UniqueConstraint(
            "uid",
            "creation_request_id",
            name="uq_scheduled_agent_jobs_uid_creation_request",
        ),
        ForeignKeyConstraint(
            ["project_id", "uid"],
            ["projects.id", "projects.uid"],
            name="fk_scheduled_agent_jobs_project_uid",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "tool_approval_mode IN ('default', 'always_trust')",
            name="ck_scheduled_agent_jobs_tool_approval_mode",
        ),
        CheckConstraint(
            "(target = 'new' AND reuse_thread_id IS NULL) OR (target IN ('new_once', 'this_session') AND reuse_thread_id IS NOT NULL)",
            name="ck_scheduled_agent_jobs_target",
        ),
        CheckConstraint(
            "(cron_expression IS NOT NULL AND run_at IS NULL AND next_run_at IS NOT NULL) OR "
            "(cron_expression IS NULL AND run_at IS NOT NULL AND (next_run_at IS NULL OR next_run_at = run_at))",
            name="ck_scheduled_agent_jobs_timing",
        ),
    )

    id = Column(String(64), primary_key=True)
    uid = Column(String(128), ForeignKey("users.uid", ondelete="CASCADE"), nullable=False, index=True)
    target = Column(String(16), nullable=False, server_default="new")
    reuse_thread_id = Column(String(64), nullable=True)
    creation_request_id = Column(String(64), nullable=False)
    creation_intent_hash = Column(String(64), nullable=False)
    project_id = Column(String(64), nullable=False, index=True)
    agent_slug = Column(String(64), nullable=False)
    name = Column(String(255), nullable=False)
    prompt = Column(Text, nullable=False)
    tool_approval_mode = Column(String(32), nullable=False, default="default")
    model_spec = Column(String(512), nullable=True)
    cron_expression = Column(String(100), nullable=True)
    run_at = Column(DateTime(timezone=True), nullable=True)
    timezone = Column(String(64), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True, index=True)
    next_run_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    @property
    def ended(self) -> bool:
        """单次计划在领取事务提交后结束，独立于手动暂停开关。"""
        return self.run_at is not None and self.next_run_at is None

    def to_dict(self) -> dict[str, Any]:
        """投影计划的状态、执行位置和用户可核对的绝对时间。"""
        enabled = bool(self.enabled and not self.ended)
        return {
            "id": self.id,
            "uid": self.uid,
            "project_id": self.project_id,
            "agent_slug": self.agent_slug,
            "name": self.name,
            "prompt": self.prompt,
            "tool_approval_mode": self.tool_approval_mode,
            "model_spec": self.model_spec,
            "cron_expression": self.cron_expression,
            "at": self._local_time(self.run_at) or format_utc_datetime(self.run_at),
            "timezone": self.timezone,
            "status": "ended" if self.ended else ("active" if enabled else "paused"),
            "enabled": enabled,
            "target": self.target,
            "target_thread_id": self.reuse_thread_id,
            "deleted_at": format_utc_datetime(self.deleted_at),
            "next_run_at": format_utc_datetime(self.next_run_at),
            "next_run_at_local": self._local_time(self.next_run_at) if enabled else None,
            "created_at": format_utc_datetime(self.created_at),
            "updated_at": format_utc_datetime(self.updated_at),
        }

    def _local_time(self, value: datetime | None) -> str | None:
        """旧计划的时区失效时，仅本地时间转换不可用。"""
        if value is None:
            return None
        try:
            if self.timezone.startswith(("+", "-")):
                zone = time.fromisoformat(f"00:00{self.timezone}").tzinfo
            else:
                zone = ZoneInfo(self.timezone)
            return value.astimezone(zone).isoformat()
        except (ValueError, OverflowError, ZoneInfoNotFoundError):
            return None


class ScheduledAgentRun(Base):
    """一次定时或手动触发意图，保存配置快照并关联统一 Input。"""

    __tablename__ = "scheduled_agent_runs"
    __table_args__ = (
        UniqueConstraint("job_id", "occurrence_key", name="uq_scheduled_agent_runs_job_occurrence"),
        UniqueConstraint("input_id", name="uq_scheduled_agent_runs_input"),
        Index("ix_scheduled_agent_runs_job_thread", "job_id", "thread_id"),
        Index("ix_scheduled_agent_runs_job_created", "job_id", "created_at"),
        Index("ix_scheduled_agent_runs_dispatching", "status", "created_at"),
        CheckConstraint("target IN ('new', 'new_once', 'this_session')", name="ck_scheduled_agent_runs_target"),
    )

    id = Column(String(64), primary_key=True)
    job_id = Column(
        String(64),
        ForeignKey("scheduled_agent_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    input_id = Column(String(64), nullable=True)
    thread_id = Column(String(64), nullable=False)
    target = Column(String(16), nullable=False, server_default="new")
    trigger = Column(String(16), nullable=False, default="scheduled")
    occurrence_key = Column(String(128), nullable=False)
    scheduled_for = Column(DateTime(timezone=True), nullable=False)
    project_id = Column(String(64), nullable=False)
    agent_slug = Column(String(64), nullable=False)
    session_title = Column(String(255), nullable=False)
    prompt = Column(Text, nullable=False)
    tool_approval_mode = Column(String(32), nullable=False)
    model_spec = Column(String(512), nullable=True)
    status = Column(String(32), nullable=False, default="dispatching")
    error_message = Column(Text, nullable=True)
    retry_after = Column(DateTime(timezone=True), nullable=True)
    dispatch_failures = Column(Integer, nullable=False, server_default="0")
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "job_id": self.job_id,
            "input_id": self.input_id,
            "thread_id": self.thread_id,
            "target": self.target,
            "trigger": self.trigger,
            "scheduled_for": format_utc_datetime(self.scheduled_for),
            "status": self.status,
            "run_id": None,
            "error_message": self.error_message,
            "created_at": format_utc_datetime(self.created_at),
            "completed_at": None,
        }


def scheduled_execution_status(occurrence: str, input_status: str | None, turn_status: str | None, run_status: str | None) -> str:
    """页面历史和工具摘要按同一次触发、输入与当前执行段展示状态。"""
    if occurrence != "submitted" or input_status is None:
        return occurrence
    if input_status == "pending":
        return "queued"
    if turn_status and turn_status != "running":
        return turn_status
    return run_status or input_status
