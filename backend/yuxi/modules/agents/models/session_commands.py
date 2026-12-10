"""会话命令的状态与持久执行许可。"""

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Index, Integer, String, Text, text

from yuxi.infrastructure.postgres.base import BusinessBase as Base

# 失联后仍须保留资源，直至恢复方确认结束或完成隔离。
COMMAND_OBLIGATION = "(session_commands.status IN ('starting','running') OR session_commands.cleanup_pending)"


class SessionCommand(Base):
    """模型命令的一次性启动许可、Runner 归属和输出事实。"""

    __tablename__ = "session_commands"
    id = Column(String(32), primary_key=True)
    thread_id = Column(String(64), nullable=False, index=True)
    uid = Column(String(128), nullable=False)
    app_id = Column(String(128))
    # 来源供审计，移除来源 Run 不会删除 Sandbox 的记录。
    run_id = Column(String(64), nullable=False, index=True)
    owner = Column(String(128), nullable=False)
    workdir_path = Column(Text, nullable=False)
    command = Column(Text, nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    timeout_seconds = Column(Integer, nullable=False)
    observed_at = Column(DateTime(timezone=True), nullable=False)
    status = Column(String(16), nullable=False)
    claimed_at = Column(DateTime(timezone=True))
    executor_id = Column(String(128))
    cancel_requested_at = Column(DateTime(timezone=True))
    cleanup_pending = Column(Boolean, nullable=False, server_default="false")
    process_ref = Column(JSON)
    output = Column(Text, nullable=False)
    output_incomplete = Column(Boolean, nullable=False, server_default="false")
    output_position = Column(BigInteger, nullable=False, server_default="0")
    exit_code = Column(Integer)
    truncated = Column(Boolean, nullable=False)

    __table_args__ = (
        Index(
            "ix_session_commands_starting",
            "started_at",
            postgresql_where=text("status = 'starting'"),
        ),
        Index(
            "ix_session_commands_running",
            "observed_at",
            postgresql_where=text("status = 'running' OR cleanup_pending"),
        ),
    )
