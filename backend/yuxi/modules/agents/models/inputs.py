"""业务 PostgreSQL 映射。"""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    and_,
)
from sqlalchemy.ext.hybrid import hybrid_property

from yuxi.infrastructure.postgres.base import JSON_VALUE
from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.modules.agents.input_sources import INDEPENDENT_EXECUTION_MODE, ROUTED_INPUT_SOURCES, requires_separate_turn
from yuxi.shared.datetime import utc_now


def queue_resume_payload() -> dict:
    """编码已有恢复意图，保持持久 JSON 协议。"""
    return {"resume_queue": True}


class AgentInput(Base):
    """持久输入只记录排队、消费和取消事实。"""

    __tablename__ = "agent_inputs"

    id = Column(String(64), primary_key=True)
    received_seq = Column(BigInteger, Identity(), nullable=False, unique=True)
    thread_id = Column(String(64), ForeignKey("sessions.thread_id"), nullable=False, index=True)
    uid = Column(String(128), nullable=False)
    app_id = Column(String(64), nullable=True)
    api_key_id = Column(Integer, nullable=True, comment="首次接收 Input 的 API Key ID 快照")
    agent_slug = Column(String(64), nullable=False)
    kind = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    turn_id = Column(String(64), nullable=True, index=True)
    consumed_run_id = Column(String(64), ForeignKey("agent_runs.id"), nullable=True, index=True)
    messages = Column(JSON_VALUE, nullable=False)
    attachment_file_ids = Column(JSON_VALUE, nullable=False, default=list)
    input_payload = Column(JSON_VALUE, nullable=False, default=dict)
    source = Column(String(32), nullable=False, default="chat")
    channel = Column(String(32), nullable=False, default="web")
    external_id = Column(String(128), nullable=True)
    origin_metadata = Column(JSON_VALUE, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)

    @hybrid_property
    def allows_steer(self) -> bool:
        """带有交付渠道或计划约束的输入需按原来源独立消费。"""
        return not requires_separate_turn(self)

    @allows_steer.expression
    def allows_steer(cls):
        """判断引导队头时也应跳过固定用途输入。"""
        return and_(
            cls.source.not_in(ROUTED_INPUT_SOURCES),
            cls.input_payload["execution_mode"].as_string().is_distinct_from(INDEPENDENT_EXECUTION_MODE),
        )

    @hybrid_property
    def resumes_queue(self) -> bool:
        """只有严格布尔 true 表示用户恢复队列。"""
        return self.input_payload.get("resume_queue") is True

    @resumes_queue.expression
    def resumes_queue(cls):
        """恢复边界沿用持久 JSON 的 SQL 布尔查询。"""
        return cls.input_payload["resume_queue"].as_boolean().is_(True)

    __table_args__ = (
        UniqueConstraint("id", "thread_id", name="uq_agent_inputs_id_thread"),
        UniqueConstraint("id", "consumed_run_id", "turn_id", name="uq_agent_inputs_execution"),
        ForeignKeyConstraint(
            ["turn_id", "thread_id"],
            ["agent_turns.id", "agent_turns.thread_id"],
            name="fk_agent_inputs_turn_thread",
        ),
        Index(
            "ix_agent_inputs_pending_head",
            "thread_id",
            (kind == "steer").self_group().desc(),
            "received_seq",
            postgresql_where=status == "pending",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint("kind IN ('follow_up', 'steer')", name="ck_agent_inputs_kind"),
        CheckConstraint(
            "(status = 'pending' AND consumed_run_id IS NULL AND consumed_at IS NULL "
            "AND turn_id IS NULL) "
            "OR (status = 'consumed' AND turn_id IS NOT NULL AND consumed_run_id IS NOT NULL "
            "AND consumed_at IS NOT NULL) "
            "OR (status = 'cancelled' AND consumed_run_id IS NULL AND turn_id IS NULL "
            "AND consumed_at IS NULL AND cancelled_at IS NOT NULL)",
            name="ck_agent_inputs_delivery",
        ),
        ForeignKeyConstraint(
            ["turn_id", "consumed_run_id"],
            ["agent_runs.turn_id", "agent_runs.id"],
            name="fk_agent_inputs_consumed_run_turn",
            use_alter=True,
        ),
    )


class AgentInputReceipt(Base):
    """独立接收序号和作用域幂等事实。"""

    __tablename__ = "agent_input_receipts"

    id = Column(String(64), primary_key=True)
    receive_seq = Column(BigInteger, Identity(), nullable=False, unique=True)
    idempotency_key = Column(String(128), nullable=False)
    uid = Column(String(128), nullable=False)
    app_id = Column(String(64), nullable=True)
    thread_id = Column(String(64), ForeignKey("sessions.thread_id"), nullable=False)
    event_type = Column(String(48), nullable=False)
    intent_hash = Column(String(64), nullable=False)
    input_id = Column(String(64), nullable=True)
    turn_id = Column(String(64), nullable=True)
    run_id = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        ForeignKeyConstraint(
            ["input_id", "thread_id"],
            ["agent_inputs.id", "agent_inputs.thread_id"],
            name="fk_agent_input_receipts_input_thread",
        ),
        ForeignKeyConstraint(
            ["turn_id", "thread_id"],
            ["agent_turns.id", "agent_turns.thread_id"],
            name="fk_agent_input_receipts_turn_thread",
        ),
        ForeignKeyConstraint(
            ["turn_id", "run_id"],
            ["agent_runs.turn_id", "agent_runs.id"],
            name="fk_agent_input_receipts_run_turn",
        ),
        CheckConstraint("run_id IS NULL OR turn_id IS NOT NULL", name="ck_agent_input_receipts_run_turn"),
        CheckConstraint("input_id IS NULL OR (turn_id IS NULL AND run_id IS NULL)", name="ck_agent_input_receipts_target"),
        Index("ix_agent_input_receipts_input_seq", "input_id", receive_seq.desc()),
        Index(
            "uq_agent_input_receipts_scope_key",
            "uid",
            "app_id",
            "thread_id",
            "idempotency_key",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ).ddl_if(dialect="postgresql"),
    )
