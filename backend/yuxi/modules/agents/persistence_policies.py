"""可选 Agent 后端对持久化投影提供的窄策略接口。

Agent 仓储只依赖这里的协议。具体后端可以登记自己的会话可见性、后台
交付和正文投影规则，避免基础执行域反向导入产品模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import ColumnElement, false, func, null, or_


class AgentPersistencePolicy(Protocol):
    """一个后端对会话目录、历史和交付投影的持久化策略。"""

    key: str

    def hidden_session_condition(self) -> ColumnElement[bool]:
        """返回应从普通目录隐藏的会话条件。"""

    def history_session_condition(self) -> ColumnElement[bool]:
        """返回使用后端专属历史投影的会话条件。"""

    def managed_agent_condition(self, agent_slug=None) -> ColumnElement[bool]:
        """返回该后端托管 Agent 的匹配条件。"""

    def background_run_condition(self) -> ColumnElement[bool]:
        """返回完成后必须有公开交付的后台 Run 条件。"""

    def published_delivery_condition(self) -> ColumnElement[bool]:
        """返回可进入该后端公开历史的交付消息条件。"""

    def published_delivery_text(self):
        """返回该后端交付消息的正文投影表达式。"""


@dataclass(frozen=True, slots=True)
class _PolicyEntry:
    key: str
    policy: AgentPersistencePolicy


_POLICIES: dict[str, _PolicyEntry] = {}


def register_agent_persistence_policy(policy: AgentPersistencePolicy) -> None:
    """登记可选后端的持久化策略，重复登记必须收敛到同一实现。"""

    key = str(policy.key).strip()
    if not key:
        raise ValueError("Agent 持久化策略缺少稳定标识")
    _POLICIES[key] = _PolicyEntry(key=key, policy=policy)


def _entries() -> tuple[_PolicyEntry, ...]:
    return tuple(_POLICIES.values())


def hidden_session_condition() -> ColumnElement[bool]:
    """匹配所有后端声明应从普通目录隐藏的会话。"""

    conditions = [entry.policy.hidden_session_condition() for entry in _entries()]
    return or_(*conditions) if conditions else false()


def history_session_condition() -> ColumnElement[bool]:
    """匹配所有使用后端专属历史投影的会话。"""

    conditions = [entry.policy.history_session_condition() for entry in _entries()]
    return or_(*conditions) if conditions else false()


def managed_agent_condition(agent_slug=None) -> ColumnElement[bool]:
    """匹配所有后端声明为托管的 Agent。"""

    conditions = [entry.policy.managed_agent_condition(agent_slug) for entry in _entries()]
    return or_(*conditions) if conditions else false()


def background_run_condition() -> ColumnElement[bool]:
    """匹配完成后必须有公开交付的后台 Run。"""

    conditions = [entry.policy.background_run_condition() for entry in _entries()]
    return or_(*conditions) if conditions else false()


def published_delivery_condition() -> ColumnElement[bool]:
    """匹配所有后端允许展示的公开交付消息。"""

    conditions = [entry.policy.published_delivery_condition() for entry in _entries()]
    return or_(*conditions) if conditions else false()


def published_delivery_text():
    """按登记顺序合并各后端公开交付的正文投影。"""

    expressions = [entry.policy.published_delivery_text() for entry in _entries()]
    if not expressions:
        return null()
    return expressions[0] if len(expressions) == 1 else func.coalesce(*expressions)
