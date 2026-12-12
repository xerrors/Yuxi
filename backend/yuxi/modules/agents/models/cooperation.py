"""会话协作等待与整树停止状态。"""

from typing import TypedDict

from pydantic import TypeAdapter
from sqlalchemy import Boolean, Column, ForeignKey, String

from yuxi.infrastructure.postgres.base import BusinessBase as Base


class CooperationWait(TypedDict):
    """等待开始时的截止时间。"""

    deadline: str


class TargetTurnWait(CooperationWait):
    """等待目标会话在调用时的活动轮次。"""

    target_turn_id: str


class DispatchedTasksWait(CooperationWait):
    """收取本轮派发且尚未报告的工作。"""

    reported_result_keys: list[str]


cooperation_wait_record = TypeAdapter(TargetTurnWait | DispatchedTasksWait)


class CooperationRuntime(Base):
    """拥有协作树停止状态，独立于用户 VM 生命周期。"""

    __tablename__ = "session_cooperation_runtimes"
    tree_root_thread_id = Column(String(64), ForeignKey("sessions.thread_id"), primary_key=True)
    stopped = Column(Boolean, nullable=False, default=False)
