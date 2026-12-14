"""对话命令独有的授权范围、输入和输出。"""

from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, String, Text

from yuxi.modules.sandbox.models import SandboxExecution


class SessionCommand(SandboxExecution):
    """对话命令与执行共用编号，状态只存于执行表。"""

    __tablename__ = "session_commands"
    id = Column(ForeignKey("sandbox_executions.id"), primary_key=True)
    thread_id = Column(String(64), nullable=False, index=True)
    app_id = Column(String(128))
    # 来源供审计，移除来源 Run 不会删除 Sandbox 的记录。
    run_id = Column(String(64), nullable=False, index=True)
    owner = Column(String(128), nullable=False)
    workdir_path = Column(Text, nullable=False)
    command = Column(Text, nullable=False)
    output = Column(Text, nullable=False)
    output_incomplete = Column(Boolean, nullable=False, server_default="false")
    output_position = Column(BigInteger, nullable=False, server_default="0")
    truncated = Column(Boolean, nullable=False)
