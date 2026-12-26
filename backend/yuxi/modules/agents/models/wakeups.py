"""会话后续执行的持久预约，不复制被关注任务的执行状态。"""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, UniqueConstraint

from yuxi.infrastructure.postgres.base import JSON_VALUE
from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.shared.datetime import utc_now

WAKEUP_CONDITION_SQL = (
    "(kind IN ('input_terminal', 'delegation_report') AND target_input_id IS NOT NULL) OR "
    "(kind IN ('github_watch', 'delegation_attention') AND target_input_id IS NULL)"
)
WAKEUP_STATUS_SQL = "status IN ('pending', 'submitted', 'cancelled', 'failed', 'skipped')"


class SessionWakeup(Base):
    """一次预约最多提交一个后续 Input；任务终态与截止时间共享这条意图。"""

    __tablename__ = "session_wakeups"

    id = Column(String(64), primary_key=True)
    thread_id = Column(String(64), ForeignKey("sessions.thread_id"), nullable=False)
    uid = Column(String(128), nullable=False)
    app_id = Column(String(64), nullable=True)
    kind = Column(String(32), nullable=False)
    due_at = Column(DateTime(timezone=True), nullable=False)
    target_input_id = Column(String(64), ForeignKey("agent_inputs.id"), nullable=True)
    condition_data = Column(JSON_VALUE, nullable=False, default=dict, server_default="{}")
    reason = Column(String(500), nullable=False)
    instruction = Column(String(2000), nullable=False)
    idempotency_key = Column(String(160), nullable=False)
    intent_hash = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    input_id = Column(String(64), ForeignKey("agent_inputs.id"), nullable=True, unique=True)
    observation = Column(JSON_VALUE, nullable=False, default=dict)
    error = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("thread_id", "idempotency_key", name="uq_session_wakeup_call"),
        CheckConstraint(WAKEUP_STATUS_SQL, name="ck_session_wakeup_status"),
        CheckConstraint(WAKEUP_CONDITION_SQL, name="ck_session_wakeup_condition"),
        CheckConstraint("status <> 'submitted' OR input_id IS NOT NULL", name="ck_session_wakeup_submission"),
        Index("ix_session_wakeups_due", "status", "due_at"),
        Index(
            "uq_session_wakeup_pending_target",
            "thread_id",
            "target_input_id",
            unique=True,
            postgresql_where=(status == "pending") & (target_input_id.is_not(None)),
        ).ddl_if(dialect="postgresql"),
    )
