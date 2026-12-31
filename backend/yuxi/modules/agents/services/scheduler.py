"""Thread 锁下领取持久输入，并在提交后投递 Run。"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.worker_health import RUN_RECONCILIATION_SECONDS
from yuxi.modules.agents.models.attachments import AgentAttachment
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.runs import AgentRunDispatch
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.attachments import AttachmentRepository
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.dispatch import AgentRunDispatchRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.services import transport
from yuxi.modules.agents.services.run_creation import create_turn_run
from yuxi.modules.workspace.services.bindings import resolve_session_workdir_binding, session_workdir_is_available
from yuxi.modules.workspace.services.quota import workspace_over_quota

RUN_DISPATCH_MAX_RETRIES = 3


async def recover_pending_dispatches() -> None:
    """补投持久 pending Run，并领取崩溃后仍处于 ready 的队头。"""
    async with pg_manager.get_async_session_context() as db:
        pending = await AgentRunDispatchRepository(db).list_due_ids()
        scopes = list(
            (
                await db.execute(
                    select(AgentInput.uid, AgentInput.agent_slug, AgentInput.thread_id)
                    .where(
                        (AgentInput.status == "pending")
                        | exists().where(
                            AgentAttachment.input_id == AgentInput.id,
                            (AgentAttachment.status == "preparing") | AgentAttachment.object_name.is_not(None),
                        )
                    )
                    .distinct()
                )
            ).all()
        )

    failures = 0
    for run_id in pending:
        if not await deliver(run_id):
            failures += 1

    for uid, agent_slug, thread_id in scopes:
        try:
            if not await dispatch_next_input(uid=uid, agent_slug=agent_slug, thread_id=thread_id):
                failures += 1
        except Exception:
            failures += 1
            logger.exception("Failed to recover ready AgentInput: {}", thread_id)

    if failures:
        raise RuntimeError(f"待执行任务补投失败：{failures} 条")


async def dispatch_next_input(*, uid: str, agent_slug: str, thread_id: str) -> bool:
    """准备附件后领取新轮次，或在提交后检查协作等待能否恢复。"""
    async with pg_manager.get_async_session_context() as db:
        agent_session = await SessionRepository(db).lock_session_by_thread_id(thread_id)
        if agent_session is None or agent_session.uid != uid or agent_session.agent_id != agent_slug:
            return True
        from yuxi.modules.agents.services.attachments import prepare_input_attachments

        # 归档只停止执行；已接收文件仍要完成提交，领取门禁由 _claim_input_dispatch 执行。
        preparing = await AttachmentRepository(db).list_preparing_inputs(thread_id, uid, agent_session.app_id)
        if preparing:
            binding = await resolve_session_workdir_binding(agent_session=agent_session, uid=uid, db=db)
            for input_item in preparing:
                await prepare_input_attachments(db=db, input_item=input_item, binding=binding)
        run_id, waiting_turn_id = await _claim_input_dispatch(db=db, agent_session=agent_session)

    if waiting_turn_id is not None:
        from yuxi.modules.agents.services.cooperation import try_recover_cooperation_wait

        await try_recover_cooperation_wait(waiting_turn_id)
    dispatch_ok = await deliver(run_id) if run_id is not None else True
    from yuxi.modules.agents.services.attachments import cleanup_prepared_sources

    async with pg_manager.get_async_session_context() as db:
        await cleanup_prepared_sources(db=db, thread_id=thread_id)
    return dispatch_ok


async def claim_next_input(*, db: AsyncSession, agent_session: Session) -> str | None:
    """在已锁 Thread 上校验并领取优先队头，返回同事务创建的首段 Run ID。"""
    run_id, _ = await _claim_input_dispatch(db=db, agent_session=agent_session)
    return run_id


async def deliver(run_id: str) -> bool:
    """True 表示本轮调度没有报错。无需投递或已处理补发耗尽时也返回 True，Run 可能尚未启动。"""
    try:
        record = await _prepare_dispatch(run_id)
    except Exception as error:
        logger.error("Run 投递检查或结算失败，等待复查。run_id={} error_type={}", run_id, type(error).__name__)
        return False

    if record is None:
        return True

    # 只有入队结果未知时才记录传输错误，让下次投递复用原编号。
    try:
        await transport.enqueue_agent_run(run_id, attempt=record.attempt)
        return True
    except Exception as error:
        logger.error("Run 投递失败，等待恢复。run_id={} error_type={}", run_id, type(error).__name__)
        try:
            async with pg_manager.get_async_session_context() as db:
                await AgentRunDispatchRepository(db).record_failure(record, error)
        except Exception as write_error:
            logger.error("无法记录投递错误。run_id={} error_type={}", run_id, type(write_error).__name__)
        return False


async def _claim_input_dispatch(*, db: AsyncSession, agent_session: Session) -> tuple[str | None, str | None]:
    """持有 Thread 锁，返回新 Run 或需要复查的协作等待 Turn。"""
    if agent_session.status != "active" or agent_session.queue_paused:
        return None, None
    if await AgentRunRepository(db).has_thread_cleanup(agent_session.thread_id):
        return None, None

    if await CooperationRepository(db).is_tree_stopped(agent_session.tree_root_thread_id):
        return None, None
    turn_repo = AgentTurnRepository(db)
    active = await turn_repo.lock_active_for_thread(thread_id=agent_session.thread_id, uid=agent_session.uid, app_id=agent_session.app_id)
    if active is not None:
        return None, active.id if active.waiting_for_cooperation else None

    from yuxi.modules.agents.services.attachments import readable_ready_prefix

    input_repo = AgentInputRepository(db)
    batch = await input_repo.ready_batch(thread_id=agent_session.thread_id, uid=agent_session.uid, app_id=agent_session.app_id)
    # 协作任务可继续，达到软配额后仍要在第一条用户新任务前停住。
    first_user_input = next((index for index, item in enumerate(batch) if item.source != "cooperation"), None)
    if first_user_input is not None and await workspace_over_quota(db, agent_session.uid):
        batch = batch[:first_user_input]
    batch = await readable_ready_prefix(db=db, batch=batch)
    if not batch or not await session_workdir_is_available(agent_session=agent_session, db=db):
        return None, None
    head = batch[0]
    turn_id = str(uuid.uuid4())
    turn = await turn_repo.create(turn_id=turn_id, thread_id=agent_session.thread_id, uid=agent_session.uid, app_id=agent_session.app_id)
    run = await create_turn_run(db=db, agent_session=agent_session, turn=turn, source=head, api_key_id=head.api_key_id, input_batch=batch)
    run_id = run.id
    messages = await input_repo.consume(inputs=batch, turn_id=turn_id, run_id=run_id)
    await AgentRunRepository(db).set_input_message(run_id, messages[0].id)
    return run_id, None


async def _prepare_dispatch(run_id: str) -> AgentRunDispatch | None:
    """返回本次要发的通知。先提交投递记录，再访问 ARQ，避免等待队列时占用行锁。"""
    interval = timedelta(seconds=RUN_RECONCILIATION_SECONDS)
    async with pg_manager.get_async_session_context() as db:
        record, check_previous = await AgentRunDispatchRepository(db).reserve(run_id, interval=interval)
    if record is None or not check_previous:
        return record

    if await transport.agent_run_waiting(run_id, attempt=record.attempt):
        return None
    # 投递编号从 1 开始，首次投递不计入补发次数。
    retries_used = record.attempt - 1
    if retries_used >= RUN_DISPATCH_MAX_RETRIES:
        await _fail_if_undelivered(record)
        return None

    async with pg_manager.get_async_session_context() as db:
        return await AgentRunDispatchRepository(db).retry(record, interval=interval)


async def _fail_if_undelivered(record: AgentRunDispatch) -> None:
    """连续补发都未能启动，按正常失败路径结束本轮并暂停剩余输入。"""
    from yuxi.modules.agents.services.event_writer import publish_run_settlement
    from yuxi.modules.agents.services.run_lifecycle import finish_run_lifecycle, lock_run_lifecycle, settle_checkpoint

    # 最新编号已查过。ARQ 可能把更早的通知重新放回队列，判失败前还要查这些编号。
    for attempt in range(1, RUN_DISPATCH_MAX_RETRIES + 1):
        if await transport.agent_run_waiting(record.run_id, attempt=attempt):
            return
    async with pg_manager.get_async_session_context() as db:
        locked = await lock_run_lifecycle(db, run_id=record.run_id, require_current=False)
        if not await AgentRunDispatchRepository(db).still_pending(record):
            return
        await settle_checkpoint(
            db=db,
            locked=locked,
            worker_id=None,
            status="failed",
            token_usage=None,
            error_type="dispatch_exhausted",
            error_message="任务未能启动，请重新提交。",
        )
    await publish_run_settlement(locked.run)
    await finish_run_lifecycle(locked.run)
