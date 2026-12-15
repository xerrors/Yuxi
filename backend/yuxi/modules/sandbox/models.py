"""用户环境与沙盒执行事实。"""

from sqlalchemy import JSON, Boolean, Column, DateTime, Index, Integer, String, Text, text

from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.shared.datetime import utc_now


class UserSandbox(Base):
    """一个用户拥有一个环境，代次只在显式重建时改变。"""

    __tablename__ = "user_sandboxes"
    uid = Column(String(128), primary_key=True)
    generation = Column(Integer, nullable=False, default=1)
    sandbox_id = Column(String(128), nullable=True)
    traffic_token = Column(Text, nullable=False, default="")
    envd_token = Column(Text, nullable=False)
    state = Column(String(32), nullable=False, default="creating")
    operation_id = Column(String(64), nullable=False)
    last_active_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    paused_at = Column(DateTime(timezone=True), nullable=True)
    pause_check_required = Column(Boolean, nullable=False, server_default=text("false"))
    error = Column(Text, nullable=True)


COMMAND_CLAIM_WINDOW_SECONDS = 30
# 失联后仍须保留资源，直至恢复方确认结束或完成隔离。
COMMAND_OBLIGATION = "(sandbox_executions.status IN ('starting','running') OR sandbox_executions.cleanup_pending)"


class SandboxExecution(Base):
    """一次性启动许可和清理责任。同步请求不保存输入输出，清理后删除。"""

    __tablename__ = "sandbox_executions"
    id = Column(String(64), primary_key=True)
    uid = Column(String(128), nullable=False, index=True)
    kind = Column(String(16), nullable=False, server_default="session")
    # 同一外部作业或临时目录的并发请求互斥，清理确认后随记录一起释放。
    request_key = Column(String(64))
    started_at = Column(DateTime(timezone=True), nullable=False)
    timeout_seconds = Column(Integer, nullable=False)
    observed_at = Column(DateTime(timezone=True), nullable=False)
    status = Column(String(16), nullable=False)
    claimed_at = Column(DateTime(timezone=True))
    executor_id = Column(String(128))
    cancel_requested_at = Column(DateTime(timezone=True))
    cleanup_pending = Column(Boolean, nullable=False, server_default="false")
    process_ref = Column(JSON)
    exit_code = Column(Integer)

    __table_args__ = (
        Index("uq_sandbox_executions_request_key", "request_key", unique=True, postgresql_where=text("request_key IS NOT NULL")),
        Index("ix_sandbox_executions_starting", "started_at", postgresql_where=text("status = 'starting'")),
        Index("ix_sandbox_executions_running", "observed_at", postgresql_where=text("status = 'running' OR cleanup_pending")),
    )
