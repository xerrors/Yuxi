"""拥有 Run 结算锁序、终态投影及持久清理；用例显式拥有提交点。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.input_sources import requires_separate_turn
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.runs import TERMINAL_RUN_STATUSES, AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.runtime.agent_backends import AgentBackendNotFoundError, get_agent_backend
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.attachments import readable_ready_prefix
from yuxi.modules.agents.services.checkpoint_retention import purge_thread_checkpoint_history
from yuxi.modules.agents.services.queue_control import pause_pending_queue
from yuxi.modules.agents.services.run_creation import create_turn_run, steer_api_key_id
from yuxi.modules.agents.services.scheduler import dispatch_next_input
from yuxi.modules.agents.services.thread_access import require_thread
from yuxi.modules.agents.services.tracing import finish_turn_observation_if_terminal
from yuxi.modules.agents.services.transport import clear_cancel_signal
from yuxi.modules.workspace.services.bindings import session_workdir_is_available


@dataclass(frozen=True, slots=True)
class RunSettlement:
    """返回本事务固定的 Run 结束原因及后续投递目标。"""

    status: str
    changed: bool
    next_run_id: str | None = None


@dataclass(frozen=True, slots=True)
class LockedRunLifecycle:
    """同一事务已取得的 Thread、Turn、Input 与 Run 边界。"""

    agent_session: Session
    turn: AgentTurn
    run: AgentRun
    steer_batch: list[AgentInput]


async def lock_run_lifecycle(
    db: AsyncSession,
    *,
    run_id: str,
    thread_id: str | None = None,
    turn_id: str | None = None,
    allow_steer: bool = False,
    require_current: bool = True,
) -> LockedRunLifecycle:
    """按 Thread→Turn→Input→Run 锁序准备结算，并在锁下重读归属。"""
    repo = AgentRunRepository(db)
    candidate = await repo.get_run(run_id)
    if candidate is None:
        raise ValueError("AgentRun 不存在")
    if thread_id is not None and candidate.thread_id != thread_id:
        raise ValueError("AgentRun 输出必须属于同一 thread")
    if turn_id is not None and candidate.turn_id != turn_id:
        raise ValueError("AgentRun 输出必须属于同一 Turn")
    agent_session = await SessionRepository(db).lock_session_by_thread_id(candidate.thread_id)
    if agent_session is None or agent_session.uid != candidate.uid or agent_session.app_id != candidate.app_id:
        raise ValueError("Run 的 Thread 归属不一致")
    turn = await AgentTurnRepository(db).get_for_scope(
        turn_id=candidate.turn_id,
        thread_id=candidate.thread_id,
        uid=candidate.uid,
        app_id=candidate.app_id,
        for_update=True,
    )
    if turn is None or (require_current and turn.current_run_id != run_id):
        raise ValueError("AgentRun 不是当前 Turn 的执行段")
    if allow_steer:
        steer_batch = await lock_ready_steer(db, agent_session=agent_session, turn=turn, current_run=candidate)
    else:
        await AgentInputRepository(db).get_pending_steer(thread_id=candidate.thread_id, uid=candidate.uid, app_id=candidate.app_id)
        steer_batch = []
    run = await repo.lock_run_for_user(run_id, candidate.uid)
    if run is None or run.thread_id != agent_session.thread_id or run.turn_id != turn.id or run.app_id != agent_session.app_id:
        raise ValueError("Run 的生命周期归属不一致")
    return LockedRunLifecycle(agent_session=agent_session, turn=turn, run=run, steer_batch=steer_batch)


async def settle_run(
    *,
    db: AsyncSession,
    run: AgentRun,
    worker_id: str | None,
    status: str,
    token_usage: dict | None,
    waitpoint: dict | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> RunSettlement:
    """为不写 checkpoint 输出的用例取得生命周期边界并结算，保留调用方事务。"""
    locked = await lock_run_lifecycle(db, run_id=run.id, allow_steer=status == "completed")
    return await settle_checkpoint(
        db=db,
        locked=locked,
        worker_id=worker_id,
        status=status,
        token_usage=token_usage,
        waitpoint=waitpoint,
        error_type=error_type,
        error_message=error_message,
    )


async def settle_checkpoint(
    *,
    db: AsyncSession,
    locked: LockedRunLifecycle,
    worker_id: str | None,
    status: str,
    token_usage: dict | None,
    waitpoint: dict | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> RunSettlement:
    """在生命周期边界内更新 Run/Turn；提交和接续投递由用例拥有。"""
    run, agent_session, turn = locked.run, locked.agent_session, locked.turn
    turn_repo = AgentTurnRepository(db)
    run_repo = AgentRunRepository(db)
    if turn.current_run_id != run.id:
        raise ValueError("Run 不是目标 Turn 的当前执行段")
    if agent_session.uid != run.uid or agent_session.app_id != run.app_id:
        raise ValueError("Run 的 Thread 归属不一致")

    if status == "completed" and locked.steer_batch:
        terminal, changed = await run_repo.set_terminal_status(run.id, status="yielded", token_usage=token_usage, worker_id=worker_id)
        if terminal is None or not changed:
            raise ValueError("Steer 接管前当前 Run 所有权已失效")
        next_run_id = await _consume_steer(db=db, agent_session=agent_session, turn=turn, previous=run, batch=locked.steer_batch)
        return RunSettlement(status="yielded", changed=True, next_run_id=next_run_id)

    if status == "interrupted" and turn.status == "running":
        if not waitpoint or waitpoint.get("run_id") != run.id:
            raise ValueError("等待终态缺少绑定当前 Run 的等待点")
        terminal, changed = await run_repo.set_terminal_status(
            run.id,
            status="interrupted",
            token_usage=token_usage,
            worker_id=worker_id,
            error_type=error_type,
            error_message=error_message,
        )
        if terminal is None or not changed:
            raise ValueError("等待终态的 Run 所有权已失效")
        await turn_repo.set_waiting(turn, run_id=run.id, waitpoint=waitpoint)

        return RunSettlement(status="interrupted", changed=True)

    if status == "completed" and turn.status == "running":
        terminal, changed = await run_repo.set_terminal_status(run.id, status="completed", token_usage=token_usage, worker_id=worker_id)
        if terminal is None or not changed:
            raise ValueError("完成终态的 Run 所有权已失效")
        await turn_repo.set_terminal(turn, status="completed", result_run_id=run.id)

        return RunSettlement(status="completed", changed=True)

    if status in {"failed", "cancelled"}:
        terminal, changed = await run_repo.set_terminal_status(
            run.id,
            status=status,
            token_usage=token_usage,
            worker_id=worker_id,
            error_type=error_type,
            error_message=error_message,
        )
        if terminal is None or not changed:
            return RunSettlement(status=terminal.status if terminal else status, changed=False)
        await pause_pending_queue(db, agent_session)
        await turn_repo.set_terminal(turn, status=status)

        return RunSettlement(status=status, changed=True)

    raise ValueError(f"Turn 状态 {turn.status} 不能接受 Run 终态 {status}")


async def reconcile_expired_run(db: AsyncSession, *, run_id: str, now: datetime | None = None) -> AgentRun | None:
    """在共同锁序下收敛失联 Run，保留过期 lease 的独立裁决与审计结果。"""
    locked = await lock_run_lifecycle(db, run_id=run_id, require_current=False)
    run = await AgentRunRepository(db).reconcile_expired_lease(run_id, now=now)
    if run is None:
        return None
    if locked.turn.current_run_id == run.id:
        await pause_pending_queue(db, locked.agent_session)
        await AgentTurnRepository(db).set_terminal(locked.turn, status="failed")
    return run


async def finish_run_lifecycle(run: AgentRun) -> None:
    """按已提交状态结束 Run 的清理和调度责任。"""
    if run.status == "cancelled":
        await clear_cancel_signal(run.id)
    if run.status in {"completed", "failed", "cancelled"}:
        await try_wake_turn_result_waiters(run.turn_id)
        if not run.runtime_cleanup_pending:
            await dispatch_next_input(uid=run.uid, agent_slug=run.agent_slug, thread_id=run.thread_id)
    elif run.status == "interrupted":
        await _notify_backend_run_interrupted(run)
    if run.status in TERMINAL_RUN_STATUSES:
        await finish_turn_observation_if_terminal(run.turn_id)
        # 终态后裁剪线程历史；失败只告警——checkpoint 不是业务事实，残留由每日清扫与脚本兜底。
        await purge_thread_checkpoint_history(run.thread_id)


async def try_wake_turn_result_waiters(turn_id: str) -> None:
    """轮次终态提交后复查相关等待，失败由周期扫描补偿。"""
    from yuxi.modules.agents.services.cooperation import try_recover_cooperation_wait

    try:
        async with pg_manager.get_async_session_context() as db:
            terminal_run = await db.scalar(
                select(AgentRun).where(AgentRun.turn_id == turn_id).order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(1)
            )
            waiting_turn_ids = await AgentTurnRepository(db).turn_result_waiters(turn_id)
    except Exception:
        logger.exception("Failed to find cooperation waiters: turn_id={}", turn_id)
        return
    if terminal_run is not None:
        await _notify_backend_turn_terminal(terminal_run, turn_id)
    for waiting_turn_id in waiting_turn_ids:
        await try_recover_cooperation_wait(waiting_turn_id)


async def _notify_backend_run_interrupted(run: AgentRun) -> None:
    """调用后端自己的中断后续钩子，普通 Agent 默认无操作。"""
    async with pg_manager.get_async_session_context() as db:
        agent = await AgentRepository(db).get_by_slug(run.agent_slug)
    if agent is None:
        return
    try:
        backend = get_agent_backend(agent.backend_id)
    except AgentBackendNotFoundError:
        return
    await backend.on_run_interrupted(run=run)


async def _notify_backend_turn_terminal(run: AgentRun, turn_id: str) -> None:
    """调用终态 Turn 所属后端的后续钩子。"""
    async with pg_manager.get_async_session_context() as db:
        agent = await AgentRepository(db).get_by_slug(run.agent_slug)
    if agent is None:
        return
    try:
        backend = get_agent_backend(agent.backend_id)
    except AgentBackendNotFoundError:
        return
    await backend.on_turn_terminal(turn_id=turn_id)


async def complete_run_runtime_cleanup(run: AgentRun) -> AgentRun:
    """收敛旧版 Run 的清理标记及尚未结算的取消。"""
    settled_turn_id = None
    async with pg_manager.get_async_session_context() as db:
        locked = await lock_run_lifecycle(db, run_id=run.id, require_current=False)
        current, turn = locked.run, locked.turn
        current.runtime_cleanup_pending = False
        if current.status == "cancelled" and turn.status == "cancelling" and turn.current_run_id == current.id:
            await AgentTurnRepository(db).set_terminal(turn, status="cancelled")
            settled_turn_id = turn.id
    if settled_turn_id is not None:
        await try_wake_turn_result_waiters(settled_turn_id)
        await finish_turn_observation_if_terminal(settled_turn_id)
    return current


async def settle_waiting_cancel(*, thread_id: str, turn_id: str, uid: str, app_id: str | None) -> bool:
    """清理等待 checkpoint，再把 cancelling Turn 变为 cancelled。"""
    scope = ActorScope(uid=uid, app_id=app_id)
    scope_keys = {"thread_id": thread_id, "turn_id": turn_id, "uid": uid, "app_id": app_id}
    async with pg_manager.get_async_session_context() as db:
        turns = AgentTurnRepository(db)
        if await turns.get_for_scope(**scope_keys) is None:
            return False
        # checkpoint 按 Thread 保存，持锁复查等待点并串行收尾。
        await require_thread(db=db, scope=scope, thread_id=thread_id, lock=True)
        turn = await turns.get_for_scope(**scope_keys, for_update=True)
        if turn is None or turn.status != "cancelling" or not turn.waitpoint:
            return False
        run = await AgentRunRepository(db).get_for_scope(run_id=turn.current_run_id, **scope_keys, for_update=True)
        if run is None or run.status != "interrupted":
            return False
        run.runtime_cleanup_pending = False
        await _clear_waitpoint_checkpoint(run)
        await turns.set_terminal(turn, status="cancelled")
    await try_wake_turn_result_waiters(turn_id)
    await finish_turn_observation_if_terminal(turn_id)
    return True


async def reconcile_cancelling_turns() -> None:
    """补偿清理进程失联后仍占用线程的 cancelling Turn。"""
    async with pg_manager.get_async_session_context() as db:
        candidates = list((await db.execute(select(AgentTurn).where(AgentTurn.status == "cancelling"))).scalars())
    failures = 0
    for candidate in candidates:
        try:
            run_id = candidate.current_run_id
            async with pg_manager.get_async_session_context() as db:
                run = await AgentRunRepository(db).get_run(run_id)
            if run is None:
                continue
            if run.status == "interrupted" and candidate.waitpoint:
                await settle_waiting_cancel(
                    thread_id=candidate.thread_id,
                    turn_id=candidate.id,
                    uid=candidate.uid,
                    app_id=candidate.app_id,
                )
            elif run.status == "cancelled":
                # 旧版可能已经单独提交了门禁释放，尚未提交 Turn 终态。
                await complete_run_runtime_cleanup(run)
        except Exception:
            failures += 1
            logger.exception("Failed to reconcile cancelling Turn: {}", candidate.id)
    if failures:
        raise RuntimeError(f"cancelling Turn recovery failed for {failures} records")


async def lock_ready_steer(db: AsyncSession, *, agent_session: Session, turn: AgentTurn, current_run: AgentRun) -> list[AgentInput]:
    """在 Thread/Turn 锁后、Run 锁前选择就绪引导。安全让位和协作恢复都要保留独立轮次。"""
    if (turn.status != "running" and not turn.waiting_for_cooperation) or agent_session.queue_paused:
        return []
    input_repo = AgentInputRepository(db)
    pending = await input_repo.get_pending_steer(
        thread_id=agent_session.thread_id,
        uid=agent_session.uid,
        app_id=agent_session.app_id,
        turn_id=turn.id,
    )
    if pending is None or requires_separate_turn(current_run) or not await session_workdir_is_available(agent_session=agent_session, db=db):
        return []
    batch = await input_repo.ready_batch(
        thread_id=agent_session.thread_id, uid=agent_session.uid, app_id=agent_session.app_id, turn_id=turn.id
    )
    if not batch or batch[0].id != pending.id or batch[0].kind != "steer":
        return []
    return await readable_ready_prefix(db=db, batch=batch)


async def _consume_steer(*, db: AsyncSession, agent_session: Session, turn: AgentTurn, previous: AgentRun, batch: list[AgentInput]) -> str:
    """消费 Thread 优先批次，在当前 Turn 建立下一执行段。"""
    input_repo = AgentInputRepository(db)
    pending = batch[0]
    run = await create_turn_run(
        db=db,
        agent_session=agent_session,
        turn=turn,
        source=pending,
        previous=previous,
        api_key_id=steer_api_key_id(previous, batch),
        input_batch=batch,
    )
    run_id = run.id
    messages = await input_repo.consume(inputs=batch, turn_id=turn.id, run_id=run_id)
    await AgentRunRepository(db).set_input_message(run_id, messages[0].id)
    return run_id


async def _clear_waitpoint_checkpoint(run: AgentRun) -> None:
    """为取消中的 Run 装配原图并清理等待 checkpoint。"""
    from yuxi.modules.agents.repositories.definitions import AgentRepository
    from yuxi.modules.agents.runtime.agent_backends import get_agent_backend
    from yuxi.modules.agents.runtime.checkpoint_cleanup import cancel_waitpoint_checkpoint
    from yuxi.modules.workspace.runtime_paths import runtime_workdir_path
    from yuxi.modules.workspace.services.bindings import resolve_session_workdir_binding

    async with pg_manager.get_async_session_context() as db:
        agent_item = await AgentRepository(db).get_by_slug(run.agent_slug)
        if agent_item is None:
            raise ValueError("等待点 Agent 不存在")
        backend = get_agent_backend(agent_item.backend_id)
        agent_session = await require_thread(
            db=db,
            scope=ActorScope(uid=run.uid, app_id=run.app_id),
            thread_id=run.thread_id,
        )
        binding = await resolve_session_workdir_binding(agent_session=agent_session, uid=run.uid, db=db)

    context = backend.context_schema()
    context.update_config(run.input_payload["context_snapshot"])
    context.update(
        {
            "tool_approval_mode": run.input_payload["context_snapshot"]["tool_approval_mode"],
            "thread_id": run.thread_id,
            "uid": run.uid,
            "run_id": run.id,
            "worker_id": "waitpoint-cleanup",
            "runtime_scope_id": run.runtime_scope_id,
            "workdir_relative_path": binding.workdir_path,
            "workdir_path": runtime_workdir_path(binding.workdir_path),
        }
    )
    # 持久 Run 与 Thread 的完整归属已验证；清理不取得资源使用授权。
    graph = await backend.get_graph(context=context, checkpoint_only=True)
    config = {"configurable": {"uid": run.uid, "thread_id": run.thread_id}}
    await cancel_waitpoint_checkpoint(graph, config)
