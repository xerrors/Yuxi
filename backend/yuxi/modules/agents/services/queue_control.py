"""调用方持有 Thread 锁，分别核对整树停止意图与当前队列暂停。"""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository


async def require_tree_running(db: AsyncSession, run: AgentRun) -> None:
    """在会话锁内重读停止意图。先中止写入事务，逐成员取消由 Worker 在事务外确认。"""
    if await CooperationRepository(db).is_tree_stopped(run.runtime_scope_id):
        raise asyncio.CancelledError("协作树已停止")


async def pause_pending_queue(db: AsyncSession, agent_session: Session) -> None:
    """调用方持有 Thread 锁，仅在仍有待办时保留暂停。"""
    agent_session.queue_paused = await AgentInputRepository(db).has_pending_inputs(
        thread_id=agent_session.thread_id, uid=agent_session.uid, app_id=agent_session.app_id
    )
