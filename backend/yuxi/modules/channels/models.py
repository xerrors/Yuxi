"""消息渠道身份、可信来信与持久出站记录。"""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint

from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.shared.datetime import utc_now


class ChannelBinding(Base):
    """同一平台账号仅由一位用户占用。重新绑定生成全新身份。"""

    __tablename__ = "channel_bindings"
    id = Column(String(64), primary_key=True)
    uid = Column(String(128), ForeignKey("users.uid", ondelete="CASCADE"), nullable=False)
    provider = Column(String(32), nullable=False)
    account = Column(String(128), nullable=False)
    credential = Column(Text, nullable=False)
    peer = Column(String(128))
    conversation = Column(String(128))
    lease_owner = Column(String(64))
    lease_until = Column(DateTime(timezone=True))
    status = Column(String(32), nullable=False, default="connecting")
    delivery_error = Column(String(200))
    __table_args__ = (UniqueConstraint("uid", "provider"), UniqueConstraint("provider", "account"))


class ChannelPairing(Base):
    """每次绑定或换码只生成一次。撤销后清除密文并保留请求标识，禁止重放。"""

    __tablename__ = "channel_pairings"
    request_id = Column(String(64), primary_key=True)
    binding_id = Column(String(64), ForeignKey("channel_bindings.id", ondelete="SET NULL"), index=True)
    action = Column(String(16), nullable=False)
    encrypted_code = Column(Text)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        Index("uq_channel_pairings_active", "binding_id", unique=True, postgresql_where=encrypted_code.is_not(None)).ddl_if(
            dialect="postgresql"
        ),
    )


class ChannelRoute(Base):
    """与来信一起落库。解绑保留来源证明，旧来信不能降级成通知或改投新账号。"""

    __tablename__ = "channel_routes"
    inbox_id = Column(String(64), ForeignKey("agent_inbox.id", ondelete="CASCADE"), primary_key=True)
    binding_id = Column(String(64), ForeignKey("channel_bindings.id", ondelete="SET NULL"), index=True)
    message_id = Column(String(128), nullable=False)


class ChannelWakeup(Base):
    """仅由原始请求或后继预约继承回复地址。"""

    __tablename__ = "channel_wakeups"
    wakeup_id = Column(String(64), ForeignKey("session_wakeups.id", ondelete="CASCADE"), primary_key=True)
    inbox_id = Column(String(64), ForeignKey("channel_routes.inbox_id", ondelete="CASCADE"), nullable=False)


class ChannelDelivery(Base):
    """主对话一条发送记录的渠道和投递状态。解绑后保留状态以供回查。"""

    __tablename__ = "channel_deliveries"
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True)
    source = Column(String(32), nullable=False)
    target = Column(String(32), nullable=False)
    status = Column(String(16), nullable=False)
    error = Column(String(200))
    __table_args__ = (CheckConstraint("status IN ('queued', 'retrying', 'sent', 'failed')", name="ck_channel_delivery_status"),)


class ChannelReply(Base):
    """与公开交付同事务排队。按绑定串行发送，重试沿用平台幂等键。"""

    __tablename__ = "channel_replies"
    id = Column(Integer, primary_key=True)
    binding_id = Column(String(64), ForeignKey("channel_bindings.id", ondelete="CASCADE"), nullable=False)
    # 空回复地址表示主动发给绑定时确认的本人私聊账号。
    message_id = Column(String(128))
    delivery_message_id = Column(Integer, ForeignKey("channel_deliveries.message_id", ondelete="CASCADE"), unique=True)
    dedup_key = Column(String(64), unique=True, nullable=False)
    body = Column(Text)
    position = Column(Integer, nullable=False, default=0)
    attempts = Column(Integer, nullable=False, default=0)
    due_at = Column(DateTime(timezone=True), default=utc_now)
    __table_args__ = (Index("ix_channel_replies_pending", "binding_id", "id", postgresql_where=due_at.is_not(None)),)
