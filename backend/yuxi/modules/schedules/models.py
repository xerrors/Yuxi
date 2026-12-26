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
REGISTERED_OCCURRENCE_STATUSES = ("dispatching", "submitted", "dispatch_failed", "dispatch_cancelled", "completed")
CHECK_OCCURRENCE_STATUSES = ("checking", "check_cancelling", "check_failed", "check_cancelled", "check_skipped")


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
        CheckConstraint("target <> 'this_session' OR project_id IS NOT NULL", name="ck_scheduled_agent_jobs_bound_project"),
        CheckConstraint(
            "(cron_expression IS NOT NULL AND run_at IS NULL AND next_run_at IS NOT NULL) OR "
            "(cron_expression IS NULL AND run_at IS NOT NULL AND (next_run_at IS NULL OR next_run_at = run_at))",
            name="ck_scheduled_agent_jobs_timing",
        ),
        CheckConstraint(
            "trigger_count >= 0 AND (max_trigger_count IS NULL OR max_trigger_count > 0)",
            name="ck_scheduled_agent_jobs_trigger_count",
        ),
    )

    id = Column(String(64), primary_key=True)
    uid = Column(String(128), ForeignKey("users.uid", ondelete="CASCADE"), nullable=False, index=True)
    target = Column(String(16), nullable=False, server_default="new")
    reuse_thread_id = Column(String(64), nullable=True)
    creation_request_id = Column(String(64), nullable=False)
    creation_intent_hash = Column(String(64), nullable=False)
    project_id = Column(String(64), nullable=True, index=True)
    agent_slug = Column(String(64), nullable=False)
    name = Column(String(255), nullable=False)
    prompt = Column(Text, nullable=False)
    tool_approval_mode = Column(String(32), nullable=False, default="default")
    model_spec = Column(String(512), nullable=True)
    cron_expression = Column(String(100), nullable=True)
    run_at = Column(DateTime(timezone=True), nullable=True)
    check_script_path = Column(String(1024), nullable=True)
    check_script_digest = Column(String(64), nullable=True)
    last_checked_at = Column(DateTime(timezone=True), nullable=True)
    check_error = Column(Text, nullable=True)
    max_trigger_count = Column(Integer, nullable=True)
    trigger_count = Column(Integer, nullable=False, default=0, server_default="0")
    ends_at = Column(DateTime(timezone=True), nullable=True)
    timezone = Column(String(64), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True, index=True)
    next_run_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    @property
    def trigger_limit_reached(self) -> bool:
        """达到次数上限时停止领取，已登记触发照常派发。"""
        return self.max_trigger_count is not None and self.trigger_count >= self.max_trigger_count

    @property
    def ended(self) -> bool:
        """判断计划是否已经用完排期、时间窗口或触发额度。"""
        return self.end_reason(utc_now()) is not None

    def end_reason(self, now: datetime) -> str | None:
        """从当前排期推导结束原因，保留下一次排期供后续编辑恢复。"""
        if self.trigger_limit_reached:
            return "trigger_limit"
        if self.ends_at is not None and (self.ends_at <= now or (self.next_run_at is not None and self.next_run_at >= self.ends_at)):
            return "deadline"
        if self.next_run_at is None:
            return "schedule_consumed"
        return None

    def can_trigger(self, now: datetime, *, manual: bool) -> bool:
        """已有时点的触发资格。手动运行只绕过自动排期窗口与暂停。"""
        if self.deleted_at is not None or self.trigger_limit_reached:
            return False
        if manual:
            return True
        return self.enabled and (self.ends_at is None or self.ends_at > now)

    def register_trigger(self, occurrence: "ScheduledAgentRun") -> None:
        """调用方持有计划锁，在同一事务内登记触发并消耗一次额度。"""
        if occurrence.status not in {"ready", "checking"} or self.trigger_limit_reached:
            raise ValueError("计划触发状态或次数额度无效")
        self.trigger_count += 1
        occurrence.status = "dispatching"

    def to_dict(self) -> dict[str, Any]:
        """投影计划的状态、执行位置和用户可核对的绝对时间。"""
        end_reason = self.end_reason(utc_now())
        enabled = bool(self.enabled and end_reason is None)
        next_run = None if end_reason else self.next_run_at
        status = "ended" if end_reason else ("active" if enabled else "paused")
        return {
            "id": self.id,
            "uid": self.uid,
            "project_id": self.project_id,
            "agent_slug": self.agent_slug,
            "name": self.name,
            "prompt": self.prompt,
            "tool_approval_mode": self.tool_approval_mode,
            "model_spec": self.model_spec,
            "check_script_path": self.check_script_path,
            "last_checked_at": format_utc_datetime(self.last_checked_at),
            "check_error": self.check_error,
            "max_trigger_count": self.max_trigger_count,
            "trigger_count": self.trigger_count,
            "cron_expression": self.cron_expression,
            "at": self._local_time(self.run_at) or format_utc_datetime(self.run_at),
            "timezone": self.timezone,
            "ends_at": self._local_time(self.ends_at) or format_utc_datetime(self.ends_at),
            "status": status,
            "stop_reason": end_reason or (None if enabled else "paused"),
            "schedule_enabled": self.enabled,
            "enabled": enabled,
            "target": self.target,
            "target_thread_id": self.reuse_thread_id,
            "deleted_at": format_utc_datetime(self.deleted_at),
            "next_run_at": format_utc_datetime(next_run),
            "next_run_at_local": self._local_time(next_run) if enabled else None,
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
        CheckConstraint("target <> 'this_session' OR project_id IS NOT NULL", name="ck_scheduled_agent_runs_bound_project"),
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
    project_id = Column(String(64), nullable=True)
    agent_slug = Column(String(64), nullable=False)
    session_title = Column(String(255), nullable=False)
    prompt = Column(Text, nullable=False)
    script_output = Column("script_event_content", Text, nullable=True)
    tool_approval_mode = Column(String(32), nullable=False)
    model_spec = Column(String(512), nullable=True)
    status = Column(String(32), nullable=False, default="dispatching")
    error_message = Column(Text, nullable=True)
    retry_after = Column(DateTime(timezone=True), nullable=True)
    dispatch_failures = Column(Integer, nullable=False, server_default="0")
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)

    @property
    def display_trigger(self) -> str:
        """保留历史展示协议，定时和手动来源本身保持不变。"""
        return scheduled_display_trigger(self.trigger, self.occurrence_key, script_matched=self.script_output is not None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "job_id": self.job_id,
            "input_id": self.input_id,
            "thread_id": self.thread_id,
            "target": self.target,
            "trigger": self.display_trigger,
            "source": scheduled_occurrence_source(self.trigger),
            "phase": scheduled_occurrence_phase(self.status, self.trigger, self.occurrence_key),
            "scheduled_for": format_utc_datetime(self.scheduled_for),
            "status": scheduled_execution_status(self.status, None, None, None),
            "run_id": None,
            "error_message": self.error_message,
            "created_at": format_utc_datetime(self.created_at),
            "completed_at": None,
        }


def scheduled_occurrence_source(trigger: str) -> str:
    """历史的 script 标记仍属于定时触发来源。"""
    return "scheduled" if trigger == "script" else trigger


def scheduled_display_trigger(trigger: str, key: str, *, script_matched: bool) -> str:
    """显示定时脚本命中，兼容旧记录的脚本事件键。"""
    return "script" if trigger == "scheduled" and (script_matched or key.startswith("script:")) else trigger


def scheduled_occurrence_phase(status: str, trigger: str, key: str) -> str:
    """区分检查与已登记执行，历史记录缺少阶段信息时保留原样。"""
    if status in REGISTERED_OCCURRENCE_STATUSES or trigger == "script" or key.startswith("script:"):
        return "execution"
    if status in CHECK_OCCURRENCE_STATUSES:
        return "check"
    return "occurrence"


def scheduled_execution_status(occurrence: str, input_status: str | None, turn_status: str | None, run_status: str | None) -> str:
    """页面历史和工具摘要按同一次触发、输入与当前执行段展示状态。"""
    if occurrence != "submitted" or input_status is None:
        return {
            "check_cancelling": "cancelling",
            "check_failed": "failed",
            "check_cancelled": "cancelled",
            "check_skipped": "skipped",
            "dispatch_failed": "failed",
            "dispatch_cancelled": "cancelled",
        }.get(occurrence, occurrence)
    if input_status == "pending":
        return "queued"
    if turn_status and turn_status != "running":
        return turn_status
    return run_status or input_status
