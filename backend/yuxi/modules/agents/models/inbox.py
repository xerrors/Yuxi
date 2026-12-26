"""外部事件收件事实及其唯一 Input 投递关联。"""

from sqlalchemy import Column, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text

from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.shared.datetime import utc_now


class AgentInbox(Base):
    """一条已接收事件至多产生一个 Input，不复制执行状态。"""

    __tablename__ = "agent_inbox"

    id = Column(String(64), primary_key=True)
    uid = Column(String(128), ForeignKey("users.uid", ondelete="CASCADE"), nullable=False)
    thread_id = Column(String(64), ForeignKey("sessions.thread_id"), nullable=False)
    source = Column(String(32), nullable=False)
    source_url = Column(Text, nullable=True)
    # 站内信保留发送时的账号和显示名，改名或注销不改写收件人的历史原件。
    sender_uid = Column(String(128), nullable=True)
    sender_name = Column(String, nullable=True)
    # 只有明确回信才记录原件与首封信的编号。跨用户的历史编号不级联删除，也不授予读取权限。
    reply_to_inbox_id = Column(String(64), nullable=True)
    mail_root_id = Column(String(64), nullable=True)
    title = Column(String(160), nullable=False)
    content = Column(Text, nullable=False)
    input_id = Column(String(64), nullable=True, unique=True)
    delivery_error = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)

    @property
    def sender(self) -> dict[str, str] | None:
        """有核实发件账号快照的事件返回发件人。"""
        if self.sender_uid:
            return {"uid": self.sender_uid, "username": self.sender_name or self.sender_uid}
        return None

    __table_args__ = (
        ForeignKeyConstraint(
            ["input_id", "thread_id"],
            ["agent_inputs.id", "agent_inputs.thread_id"],
            name="fk_agent_inbox_input_thread",
        ),
        Index("ix_agent_inbox_owner_recent", "uid", created_at.desc(), "id"),
        Index("ix_agent_inbox_sent", "sender_uid", created_at.desc(), "id", postgresql_where=sender_uid.is_not(None)),
        Index("ix_agent_inbox_mail_root", "mail_root_id", postgresql_where=mail_root_id.is_not(None)),
        Index("ix_agent_inbox_pending", "created_at", "id", postgresql_where=input_id.is_(None)).ddl_if(dialect="postgresql"),
    )
