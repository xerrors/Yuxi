"""Assistant 后端的通用持久化策略登记。"""

from __future__ import annotations

from sqlalchemy import and_, select

from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.persistence_policies import register_agent_persistence_policy
from yuxi.modules.assistant.models.binding import Assistant


class AssistantPersistencePolicy:
    """把 Assistant 专属投影挂到通用 Agent 仓储的窄接口。"""

    key = "assistant"

    def hidden_session_condition(self):
        from yuxi.modules.assistant.repositories.bindings import registered_assistant_main_thread

        return registered_assistant_main_thread(Session.tree_root_thread_id)

    def history_session_condition(self):
        from yuxi.modules.assistant.repositories.visibility import assistant_history_condition

        return assistant_history_condition()

    def managed_agent_condition(self, agent_slug=None):
        conditions = [Assistant.agent_id == Agent.id]
        if agent_slug is not None:
            conditions.append(Agent.slug == agent_slug)
        # 委派列表按外层会话匹配；把会话表放入子查询会让一条助理记录遮住所有普通任务。
        outer = Session if agent_slug is not None else Agent
        return select(Assistant.uid).where(*conditions).correlate(outer).exists()

    def background_run_condition(self):
        from yuxi.modules.assistant.repositories.visibility import assistant_internal_input_condition

        main_thread = select(Assistant.uid).where(Assistant.main_thread_id == AgentRun.thread_id).exists()
        return and_(
            assistant_internal_input_condition(AgentRun),
            main_thread | AgentRun.source.in_(("assistant_wakeup", "assistant_inbox")),
        )

    def published_delivery_condition(self):
        from yuxi.modules.assistant.repositories.visibility import published_delivery_condition

        return published_delivery_condition()

    def published_delivery_text(self):
        from yuxi.modules.assistant.repositories.visibility import published_delivery_text

        return published_delivery_text()


def register_assistant_persistence_policy() -> None:
    """登记 Assistant 的目录、历史、未读和交付规则。"""

    register_agent_persistence_policy(AssistantPersistencePolicy())
