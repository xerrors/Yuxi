"""Turn 等待、恢复、取消及明确结果查询。"""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.agents.models.inputs import AgentInputReceipt
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.receipts import ReceiptIntent, input_intent_hash, require_idempotency_key, require_receipt_replay
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.input_receipt import AgentInputReceiptRepository
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.queue_control import pause_pending_queue
from yuxi.modules.agents.services.run_creation import create_resume_run
from yuxi.modules.agents.services.run_lifecycle import settle_waiting_cancel, try_wake_turn_result_waiters
from yuxi.modules.agents.services.scheduler import deliver
from yuxi.modules.agents.services.thread_access import require_thread
from yuxi.modules.agents.services.tracing import finish_turn_observation_if_terminal
from yuxi.modules.agents.services.transport import publish_cancel_signals
from yuxi.modules.workspace.services.bindings import ensure_session_workdir_available
from yuxi.shared.errors import InvalidInputError, InvalidOperationError, ResourceNotFoundError, StateConflictError


async def require_running_session(db: AsyncSession, *, run_id: str, uid: str, worker_id: str) -> tuple[AgentRun, Session]:
    """按来源 Run 校验执行身份，不能用模型传入的 UID 扩大授权。"""
    run = await AgentRunRepository(db).get_run_for_user(run_id, uid)
    if run is None or not run.has_running_lease(worker_id):
        raise ValueError("工具调用需要当前 Worker 持有有效租约的运行中 Run")
    caller = await db.get(Session, run.session_record_id)
    turn = await db.get(AgentTurn, run.turn_id)
    if (
        caller is None
        or caller.status != "active"
        or caller.uid != run.uid
        or caller.app_id != run.app_id
        or caller.thread_id != run.thread_id
        or caller.tree_root_thread_id != run.runtime_scope_id
        or turn is None
        or turn.current_run_id != run.id
        or turn.status != "running"
    ):
        raise ValueError("调用者的执行归属已失效")
    if await CooperationRepository(db).is_tree_stopped(caller.tree_root_thread_id):
        # 停止意图先于逐成员取消提交；抢先进入模型边界的成员也按取消收敛。
        await cancel_turn(
            db=db,
            scope=ActorScope(uid=run.uid, app_id=run.app_id),
            thread_id=caller.thread_id,
            turn_id=turn.id,
            idempotency_key=f"tree-stop:{turn.id}",
        )
        raise asyncio.CancelledError("协作树已停止")
    return run, caller


async def lock_file_writer(db: AsyncSession, *, uid: str, thread_id: str, run_id: str, worker_id: str, memory: bool = False) -> AgentRun:
    """按 Agent、执行身份、会话、Run 的顺序加锁，让撤权、取消和文件发布有确定的先后关系。"""
    if not all((uid, thread_id, run_id, worker_id)):
        raise ValueError("文件写入缺少执行身份")
    runs = AgentRunRepository(db)
    source = await runs.get_run_for_user(run_id, uid)
    if source is None or source.thread_id != thread_id:
        raise ValueError("文件写入的运行记录已失效")
    slug, app_id = source.agent_slug, source.app_id
    if await AgentRepository(db).lock_execution_access(slug=slug, uid=uid, app_id=app_id) is None:
        raise PermissionError("执行账号或 Agent 使用权限已失效")
    caller = await SessionRepository(db).lock_session_by_thread_id(thread_id)
    if caller is None or caller.uid != uid or caller.app_id != app_id:
        raise ValueError("文件写入的会话已失效")
    current, _ = await require_running_session(db, run_id=run_id, uid=uid, worker_id=worker_id)
    if current.agent_slug != slug:
        raise ValueError("文件写入的 Agent 已改变")
    if memory:
        run = await runs.lock_memory_write(run_id, uid=uid, worker_id=worker_id, thread_id=thread_id)
        if run is None:
            raise ValueError("Memory 写入对应的 AgentRun 不存在")
        return run
    return await runs.lock_output_persistence(run_id, worker_id=worker_id, thread_id=thread_id)


async def resume_turn(
    *,
    db: AsyncSession,
    scope: ActorScope,
    thread_id: str,
    turn_id: str,
    waitpoint_id: str,
    response: dict,
    idempotency_key: str,
) -> dict:
    """一次性消费明确等待点，在同一 Turn 建立下一段恢复 Run。"""
    require_idempotency_key(idempotency_key)
    event_type = "yuxi.session.input.resume"
    intent_hash = input_intent_hash(event_type, turn_id, waitpoint_id, response)
    intent = ReceiptIntent(idempotency_key, event_type, intent_hash)
    existing = await intent.replay(db, scope, thread_id)
    if existing is not None:
        return _accepted(existing)

    agent_session = await require_thread(db=db, scope=scope, thread_id=thread_id)
    # 与 Agent 删除保持 Agent → Session 的锁序。
    from yuxi.modules.identity.repositories.users import UserRepository

    user = await UserRepository(db).get_by_uid(scope.uid)
    agent = (
        None
        if user is None or user.is_deleted
        else await AgentRepository(db).get_visible_by_slug(
            slug=agent_session.agent_id,
            user=user,
            for_key_share=True,
        )
    )
    if agent is None:
        raise ResourceNotFoundError("Agent 不可访问")
    agent_session = await require_thread(db=db, scope=scope, thread_id=thread_id, lock=True)
    if agent_session.status != "active":
        raise StateConflictError("Thread 已归档")
    turn_repo = AgentTurnRepository(db)
    turn = await turn_repo.get_for_scope(turn_id=turn_id, thread_id=thread_id, uid=scope.uid, app_id=scope.app_id, for_update=True)
    if turn is None:
        raise ResourceNotFoundError("Turn 不存在")
    existing = await intent.replay(db, scope, thread_id)
    if existing is not None:
        return _accepted(existing)
    waitpoint = turn.waitpoint
    if turn.status != "waiting" or not waitpoint or waitpoint.get("id") != waitpoint_id:
        raise StateConflictError("等待点已变化或已被消费")
    previous = await AgentRunRepository(db).get_run(turn.current_run_id)
    if previous is None or previous.status != "interrupted" or waitpoint.get("run_id") != previous.id:
        raise StateConflictError("等待点与 interrupted Run 不一致")
    resume_value = _validate_resume_response(waitpoint, response)
    await ensure_session_workdir_available(agent_session=agent_session, uid=scope.uid, db=db)

    run = await create_resume_run(
        db=db,
        agent_session=agent_session,
        turn=turn,
        previous=previous,
        api_key_id=scope.api_key_id,
        response=response,
        metadata={
            "resume": resume_value,
            "waitpoint_id": waitpoint_id,
            "rejected_tool_calls": [
                call["tool_call_id"]
                for call, decision in zip(waitpoint.get("calls", []), resume_value.get("decisions", []))
                if decision["type"] == "reject"
            ],
        },
    )
    run_id = run.id
    receipt = await intent.record(db, scope, thread_id, turn_id=turn.id, run_id=run_id)

    await db.commit()
    await deliver(run_id)
    return _accepted(receipt)


async def cancel_turn(
    *,
    db: AsyncSession,
    scope: ActorScope,
    thread_id: str,
    turn_id: str | None,
    idempotency_key: str,
    expected_run_id: str | None = None,
    cleanup_waiting: bool = True,
) -> dict:
    """取消指定轮次，保留已产生副作用与待消费输入。"""
    require_idempotency_key(idempotency_key)
    event_type = "agent.session.input.cancel"
    receipt_repo = AgentInputReceiptRepository(db)
    existing = await receipt_repo.get_for_scope(uid=scope.uid, app_id=scope.app_id, thread_id=thread_id, idempotency_key=idempotency_key)
    if existing is not None:
        require_receipt_replay(existing, event_type, input_intent_hash(event_type, turn_id, expected_run_id))
        return _accepted(existing)

    agent_session = await require_thread(db=db, scope=scope, thread_id=thread_id, lock=True)
    existing = await receipt_repo.get_for_scope(uid=scope.uid, app_id=scope.app_id, thread_id=thread_id, idempotency_key=idempotency_key)
    turn_repo = AgentTurnRepository(db)
    turn = (
        await turn_repo.get_for_scope(turn_id=turn_id, thread_id=thread_id, uid=scope.uid, app_id=scope.app_id, for_update=True)
        if turn_id is not None
        else await turn_repo.lock_active_for_thread(thread_id=thread_id, uid=scope.uid, app_id=scope.app_id)
    )
    return await cancel_locked_turn(
        db=db,
        agent_session=agent_session,
        turn=turn,
        idempotency_key=idempotency_key,
        requested_turn_id=turn_id,
        expected_run_id=expected_run_id,
        existing=existing,
        cleanup_waiting=cleanup_waiting,
    )


async def cancel_locked_turn(
    *,
    db: AsyncSession,
    agent_session: Session,
    turn: AgentTurn | None,
    idempotency_key: str,
    requested_turn_id: str | None,
    existing: AgentInputReceipt | None,
    expected_run_id: str | None = None,
    cleanup_waiting: bool = True,
) -> dict:
    """调用方按授权范围锁定会话、轮次并查询回执。取消当前轮次时，请求指纹保留原始空 ID。"""
    thread_id = agent_session.thread_id
    event_type = "agent.session.input.cancel"
    intent_hash = input_intent_hash(event_type, requested_turn_id, expected_run_id)
    if existing is not None:
        require_receipt_replay(existing, event_type, intent_hash)
        return _accepted(existing)
    turn_repo = AgentTurnRepository(db)
    if turn is None:
        raise ResourceNotFoundError("Turn 不存在")
    if expected_run_id is not None and turn.current_run_id != expected_run_id:
        raise StateConflictError("当前 Run 已变化")
    if turn.status not in {"running", "waiting", "cancelling", "cancelled"}:
        raise StateConflictError("Turn 已结束，无法取消")

    cancelled_run_ids: list[str] = []
    waiting_cleanup = False
    terminal_changed = False
    if turn.status != "cancelled":
        await pause_pending_queue(db, agent_session)
        waiting_cleanup = turn.status == "waiting" or (turn.status == "cancelling" and bool(turn.waitpoint))
        if turn.status != "cancelling":
            await turn_repo.set_cancelling(turn)
        run = await AgentRunRepository(db).get_run(turn.current_run_id)
        if run is None:
            raise ValueError("Turn 当前 Run 不存在")
        if run.status in {"pending", "running", "cancel_requested"}:
            run, cancelled_run_ids = await AgentRunRepository(db).request_cancel_run(run_id=run.id, uid=agent_session.uid)
            if run.status == "cancelled" and not run.runtime_cleanup_pending:
                await turn_repo.set_terminal(turn, status="cancelled")
                terminal_changed = True
        elif run.status == "cancelled":
            if not run.runtime_cleanup_pending:
                await turn_repo.set_terminal(turn, status="cancelled")
                terminal_changed = True
        elif run.status != "interrupted" or not waiting_cleanup:
            raise StateConflictError("当前 Run 已结束，取消目标已变化")

    receipt = await AgentInputReceiptRepository(db).create(
        receipt_id=str(uuid.uuid4()),
        idempotency_key=idempotency_key,
        uid=agent_session.uid,
        app_id=agent_session.app_id,
        thread_id=thread_id,
        event_type=event_type,
        intent_hash=intent_hash,
        turn_id=turn.id,
        run_id=turn.current_run_id,
    )

    await db.commit()
    if terminal_changed:
        await try_wake_turn_result_waiters(turn.id)
        await finish_turn_observation_if_terminal(turn.id)
    if cancelled_run_ids:
        await publish_cancel_signals(cancelled_run_ids)
    if waiting_cleanup and cleanup_waiting:
        try:
            await settle_waiting_cancel(thread_id=thread_id, turn_id=turn.id, uid=agent_session.uid, app_id=agent_session.app_id)
        except Exception:
            # 取消已提交；保留 cancelling，由后台重试并报告恢复失败。
            logger.exception("Failed to settle accepted cancellation: {}", turn.id)
    return _accepted(receipt)


async def get_turn_snapshot(*, db: AsyncSession, scope: ActorScope, thread_id: str, turn_id: str) -> dict:
    """按明确 Turn 关系读取执行段、等待点和最终结果。"""
    await require_thread(db=db, scope=scope, thread_id=thread_id)
    turn_repo = AgentTurnRepository(db)
    turn = await turn_repo.get_for_scope(turn_id=turn_id, thread_id=thread_id, uid=scope.uid, app_id=scope.app_id)
    if turn is None:
        raise ResourceNotFoundError("Turn 不存在")
    from yuxi.modules.agents.services.public_items import serialize_public_run

    runs = await turn_repo.list_runs(turn.id)
    input_ids = await AgentInputRepository(db).input_ids_for_runs([run.id for run in runs])
    result_run = next((run for run in runs if run.id == turn.result_run_id), None)
    current_run = next((run for run in runs if run.id == turn.current_run_id), None)
    output = None
    if result_run is not None and result_run.output_message_id is not None:
        output_message = await db.get(Message, result_run.output_message_id)
        if output_message is None or output_message.run_id != result_run.id or output_message.turn_id != turn.id:
            raise ValueError("Turn 最终结果消息归属不一致")
        from yuxi.modules.agents.services.public_items import serialize_public_items

        output = serialize_public_items(output_message, result_run, turn.result_run_id)
    audits = await turn_repo.list_model_usage_audits(turn.id)
    from yuxi.modules.agents.services.public_resources import turn_core

    started_at = min((run.started_at for run in runs if run.started_at), default=None)
    return {
        "core": turn_core(turn, current_run, started_at=started_at),
        "turn_id": turn.id,
        "thread_id": thread_id,
        "status": turn.status,
        "current_run_id": turn.current_run_id,
        "result_run_id": turn.result_run_id,
        "waitpoint": turn.waitpoint,
        "cancellation_pending": turn.status == "cancelling",
        "runs": [serialize_public_run(run, input_ids[run.id]) for run in runs],
        "output": output,
        "usage": _summarize_turn_usage(audits),
        "error": (
            {"type": current_run.error_type, "message": current_run.error_message}
            if turn.status in {"failed", "cancelled"} and current_run is not None
            else None
        ),
    }


def _summarize_turn_usage(audits: list[Message]) -> dict:
    """每个 Model operation 只计一次，并明确缺失或未完成的用量。"""
    totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    missing = 0
    counted = 0
    for audit in audits:
        usage = audit.usage if isinstance(audit.usage, dict) else {}
        valid = (
            bool(audit.operation_id)
            and audit.execution_status == "completed"
            and all(isinstance(usage.get(key), int) and not isinstance(usage[key], bool) and usage[key] >= 0 for key in totals)
        )
        if not valid:
            missing += 1
            continue
        for key in totals:
            totals[key] += usage[key]
        counted += 1
    return {
        "available": counted > 0,
        "complete": bool(audits) and missing == 0,
        "operations": counted,
        "missing_operations": missing,
        **totals,
    }


async def list_turn_page(
    *,
    db: AsyncSession,
    scope: ActorScope,
    thread_id: str,
    after: str | None,
    limit: int,
    order: str,
) -> dict:
    """批量投影轮次列表，完整输出由单轮资源查询。"""
    await require_thread(db=db, scope=scope, thread_id=thread_id)
    repo = AgentTurnRepository(db)
    try:
        rows = await repo.list_page(thread_id=thread_id, uid=scope.uid, app_id=scope.app_id, after=after, limit=limit, order=order)
    except ValueError as exc:
        raise InvalidOperationError(str(exc)) from exc
    starts = await repo.get_start_times(turn_ids=[turn.id for turn, _run in rows[:limit]], uid=scope.uid, app_id=scope.app_id)
    from yuxi.modules.agents.services.public_resources import turn_core

    data = [
        {
            **turn_core(turn, run, started_at=starts.get(turn.id)),
            "yuxi": {
                "current_run_id": turn.current_run_id,
                "result_run_id": turn.result_run_id,
                "waitpoint": turn.waitpoint,
            },
        }
        for turn, run in rows[:limit]
    ]
    return {
        "object": "list",
        "data": data,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
        "has_more": len(rows) > limit,
    }


def _validate_resume_response(waitpoint: dict, response: dict) -> dict:
    """将结构化回答或审批核对为 LangGraph resume payload。"""
    if not isinstance(response, dict):
        raise InvalidInputError("恢复响应必须是对象")
    if waitpoint["kind"] == "answer":
        if response.get("type") != "answer" or not isinstance(response.get("answers"), list):
            raise InvalidInputError("等待点需要 answer 响应")
        questions = waitpoint.get("questions") or []
        answers = response["answers"]
        expected_ids = [question.get("question_id") for question in questions]
        received_ids = [item.get("question_id") for item in answers if isinstance(item, dict)]
        if len(answers) != len(questions) or received_ids != expected_ids:
            raise InvalidInputError("回答必须覆盖等待点全部问题并保持顺序")
        if any(not isinstance(item.get("answer"), (str, list, dict)) for item in answers):
            raise InvalidInputError("回答内容类型无效")
        return {item["question_id"]: item["answer"] for item in answers}

    if waitpoint["kind"] == "approval":
        if response.get("type") != "approval" or not isinstance(response.get("decisions"), list):
            raise InvalidInputError("等待点需要 approval 响应")
        calls = waitpoint.get("calls") or []
        decisions = response["decisions"]
        received_ids = [item.get("call_id") for item in decisions if isinstance(item, dict)]
        if len(decisions) != len(calls) or received_ids != [call.get("call_id") for call in calls]:
            raise InvalidInputError("审批必须覆盖等待点全部调用并保持顺序")
        if any(item.get("decision") not in call.get("allowed_decisions", []) for item, call in zip(decisions, calls)):
            raise InvalidInputError("审批决定不在允许范围内")
        return {"decisions": [{"type": item["decision"]} for item in decisions]}

    raise StateConflictError("等待点类型无效")


def _accepted(receipt) -> dict:
    """返回首次固定的控制目标。"""
    return {
        "event_id": receipt.id,
        "thread_id": receipt.thread_id,
        "turn_id": receipt.turn_id,
        "run_id": receipt.run_id,
        "status": "accepted",
    }
