"""助理后续执行策略与通用会话唤醒模型。"""

from typing import Literal

from yuxi.modules.agents.models.wakeups import (
    SessionWakeup,
    WAKEUP_CONDITION_SQL,
    WAKEUP_STATUS_SQL,
)

GITHUB_WATCH_FIELDS = ("task_id", "ref", "when")
AUTONOMOUS_WAKEUP_KINDS = ("input_terminal", "github_watch")
DelegationReportPolicy = Literal["all", "exceptions", "silent"]

__all__ = [
    "AUTONOMOUS_WAKEUP_KINDS",
    "GITHUB_WATCH_FIELDS",
    "DelegationReportPolicy",
    "SessionWakeup",
    "WAKEUP_CONDITION_SQL",
    "WAKEUP_STATUS_SQL",
]
