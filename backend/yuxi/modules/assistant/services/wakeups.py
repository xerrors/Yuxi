"""登记会话后续工作，条件成立时原子接收新输入。"""

import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.receipts import tool_idempotency_key
from yuxi.modules.agents.repositories.definitions import AgentRepository
from yuxi.modules.agents.repositories.input import AgentInputRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.cooperation import SessionCooperationService, read_task_states
from yuxi.modules.agents.services.inputs import accept_locked, background_queue_paused
from yuxi.modules.agents.services.scheduler import dispatch_next_input
from yuxi.modules.agents.services.threads import cancel_input_locked
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.agents.models.wakeups import SessionWakeup
from yuxi.modules.assistant.models.wakeups import GITHUB_WATCH_FIELDS
from yuxi.modules.assistant.repositories.origins import INBOX_ONLY_KEY, is_inbox_only
from yuxi.modules.assistant.repositories.outbox import WAKEUP_DELIVERY_KEY
from yuxi.modules.assistant.repositories.wakeups import SessionWakeupRepository
from yuxi.modules.assistant.services.delegation_reports import create_attention_report, require_delegation_report_source
from yuxi.modules.assistant.services.delivery import authorize_wakeup_delivery, inherit_route
from yuxi.modules.assistant.services.github import GitHubWatchCheck, github_watch_condition, require_github_task
from yuxi.modules.channels.registry import DeliveryChannel
from yuxi.modules.identity.models import User
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, ResourceNotFoundError, StateConflictError
from yuxi.shared.hashing import json_intent_hash

MAX_PENDING_AUTONOMOUS_WAKEUPS = 20
MAX_DAILY_AUTONOMOUS_WAKEUPS = 20
MIN_WAKEUP_DELAY_SECONDS = 60


class SessionWakeupService:
    """运行工具只能预约唤醒自己的会话，身份不由模型参数提供。"""

    def __init__(self, db, *, run_id: str, uid: str, worker_id: str):
        """绑定当前执行身份与业务事务。"""
        self.db = db
        self.cooperation = SessionCooperationService(db, run_id=run_id, uid=uid, worker_id=worker_id)
        self.repo = SessionWakeupRepository(db)

    async def schedule(
        self,
        *,
        reason: str,
        instruction: str,
        call_id: str,
        input_id: str,
        timeout_seconds: int,
        channel: DeliveryChannel | None = None,
    ) -> dict:
        """登记立即返回；重放沿用原截止时间，不重复创建。"""
        validate_wakeup(reason, instruction, input_id, timeout_seconds)
        run, caller, turn = await self._lock_caller()
        await self._fence(turn)
        key = tool_idempotency_key(f"turn:{turn.id}:tool:{call_id}", max_length=160)
        intent = json_intent_hash(
            {
                "kind": "input_terminal",
                "input_id": input_id,
                "timeout_seconds": timeout_seconds,
                "reason": reason,
                "instruction": instruction,
                "channel": channel,
            }
        )
        existing = await self.repo.find_call(caller.thread_id, key)
        if existing is not None:
            if existing.intent_hash != intent:
                raise StateConflictError("同一工具调用已用于不同预约参数")
            return await wakeup_view(self.db, existing)
        now = utc_now()
        target = (await read_task_states(self.db, caller, input_ids=[input_id]))[0]
        if target["session_id"] == caller.thread_id:
            raise InvalidInputError("不能预约等待当前主会话自身的输入")
        existing = await self.repo.open_target(caller.thread_id, input_id)
        if existing is not None:
            raise StateConflictError(f"目标已有有效预约 {existing.id}；请核对后先取消再登记")
        await self._require_capacity(caller.thread_id, now)
        condition = {}
        if channel is not None:
            condition[WAKEUP_DELIVERY_KEY] = await authorize_wakeup_delivery(self.db, run, channel)
        if await is_inbox_only(self.db, run):
            condition[INBOX_ONLY_KEY] = True
        wakeup = SessionWakeup(
            id=str(uuid.uuid4()),
            thread_id=caller.thread_id,
            uid=caller.uid,
            app_id=caller.app_id,
            kind="input_terminal",
            due_at=now + timedelta(seconds=timeout_seconds),
            target_input_id=input_id,
            reason=reason,
            instruction=instruction,
            idempotency_key=key,
            intent_hash=intent,
            condition_data=condition,
        )
        self.db.add(wakeup)
        await inherit_route(self.db, run, wakeup)
        await self.db.commit()
        return await wakeup_view(self.db, wakeup)

    async def watch_github(self, *, task_id: str, ref: str, when: str, instruction: str, call_id: str) -> dict:
        """从本人直接对话登记一次 GitHub 条件唤醒，关联文件只提供范围。"""
        if not isinstance(instruction, str) or not 1 <= len(instruction.strip()) <= 2000 or "\x00" in instruction:
            raise InvalidInputError("instruction 长度必须为 1 至 2000，且不能含空字符")
        condition = github_watch_condition(task_id, ref, when)
        intent = json_intent_hash({"kind": "github_watch", "condition": condition, "instruction": instruction})
        run, caller, turn = await self._lock_caller()
        binding = await self.db.get(Assistant, caller.uid)
        if binding is None or binding.main_thread_id != caller.thread_id or run.source not in DIRECT_INPUT_SOURCES:
            raise InvalidInputError("GitHub 跟进仅能在本人助理主对话中由用户直接委托")
        await self._fence(turn)
        key = tool_idempotency_key(f"turn:{turn.id}:tool:{call_id}", max_length=160)
        existing = await self.repo.find_call(caller.thread_id, key)
        if existing is not None:
            if existing.intent_hash != intent:
                raise StateConflictError("同一工具调用已用于不同预约参数")
            return await wakeup_view(self.db, existing)
        await require_github_task(caller.uid, condition)
        existing = await self.repo.open_github_watch(caller, condition)
        if existing is not None:
            raise StateConflictError(f"该条件已有有效跟进 {existing.id}，可用 list_wakeups 核对")
        now = utc_now()
        await self._require_capacity(caller.thread_id, now)
        wakeup = SessionWakeup(
            id=str(uuid.uuid4()),
            thread_id=caller.thread_id,
            uid=caller.uid,
            app_id=caller.app_id,
            kind="github_watch",
            due_at=now,
            condition_data=condition,
            reason=f"跟进 {condition['ref'].removeprefix('github:')}",
            instruction=instruction,
            idempotency_key=key,
            intent_hash=intent,
        )
        self.db.add(wakeup)
        await inherit_route(self.db, run, wakeup)
        await self.db.commit()
        return await wakeup_view(self.db, wakeup)

    async def list(self) -> dict:
        """列出自己的近期安排及真实 Input 执行状态。"""
        _, caller = await self.cooperation.caller()
        return {
            "wakeups": [
                _wakeup_view(row, input_status, turn_id, execution_status)
                for row, input_status, turn_id, execution_status in await self.repo.list_for_thread(caller.thread_id)
            ]
        }

    async def cancel(self, *, wakeup_id: str) -> dict:
        """取消预约及其尚未消费的输入，不取消被关注的任务。"""
        _, caller, turn = await self._lock_caller()
        wakeup = await self.repo.lock(wakeup_id, caller)
        if wakeup is None:
            raise ResourceNotFoundError("唤醒预约不存在")
        # Input 锁先于 Run fence；同一事务保护取消与来源租约。
        item = None
        if wakeup.input_id:
            item = await AgentInputRepository(self.db).get_for_scope(
                input_id=wakeup.input_id, thread_id=caller.thread_id, uid=caller.uid, app_id=caller.app_id, for_update=True
            )
        pending = await self.repo.report_attentions(wakeup) if wakeup.kind == "delegation_report" else []
        await self._fence(turn)
        for attention, attention_input, _ in pending:
            await cancel_wakeup_locked(self.db, caller, attention, item=attention_input)
        await cancel_wakeup_locked(self.db, caller, wakeup, item=item)
        await self.db.commit()
        return await wakeup_view(self.db, wakeup)

    async def _lock_caller(self):
        """沿 Thread→Turn 锁序确认副作用所属的当前工作。"""
        run, caller = await self.cooperation.caller()
        caller = await SessionRepository(self.db).lock_session_by_thread_id(caller.thread_id)
        await require_wakeup_receiver(self.db, caller)
        turn = await AgentTurnRepository(self.db).lock_active_for_thread(thread_id=caller.thread_id, uid=caller.uid, app_id=caller.app_id)
        if turn is None or turn.id != run.turn_id or turn.current_run_id != run.id or turn.status != "running":
            raise StateConflictError("来源 Turn 已失效，不能修改预约")
        return run, caller, turn

    async def _fence(self, turn):
        """持有 Thread/Turn 后锁定 Run，直到预约副作用提交。"""
        run = await self.cooperation.lock_source_run()
        if run.turn_id != turn.id or turn.current_run_id != run.id:
            raise StateConflictError("来源 Run 已不属于当前 Turn")

    async def _require_capacity(self, thread_id: str, now: datetime) -> None:
        """各类自主跟进共用持久额度。"""
        pending, recent = await self.repo.autonomous_counts(thread_id, now)
        if pending >= MAX_PENDING_AUTONOMOUS_WAKEUPS or recent >= MAX_DAILY_AUTONOMOUS_WAKEUPS:
            raise InvalidInputError(
                f"自主预约已达到待处理 {MAX_PENDING_AUTONOMOUS_WAKEUPS} 条或 24 小时内新建 {MAX_DAILY_AUTONOMOUS_WAKEUPS} 条的上限"
            )


async def dispatch_wakeup(db, wakeup_id: str, *, check: GitHubWatchCheck | None = None) -> str | None:
    """同事务裁决条件、接收 Input 与关联预约，提交后复用既有派发。"""
    row = await db.get(SessionWakeup, wakeup_id)
    if row is None or row.kind not in {"input_terminal", "delegation_report", "github_watch"}:
        return None
    caller = await SessionRepository(db).lock_session_by_thread_id(row.thread_id, skip_locked=True)
    if caller is None:
        return None
    active = await AgentTurnRepository(db).lock_active_for_thread(thread_id=caller.thread_id, uid=caller.uid, app_id=caller.app_id)
    row = await SessionWakeupRepository(db).lock(wakeup_id, caller)
    if row is None or row.status != "pending":
        return row.input_id if row else None
    try:
        await require_wakeup_receiver(db, caller)
        if row.kind == "github_watch":
            binding = await db.get(Assistant, caller.uid)
            if binding is None or binding.main_thread_id != caller.thread_id:
                raise ResourceNotFoundError("GitHub 跟进的助理主对话已失效")
        if row.kind == "delegation_report":
            await require_delegation_report_source(db, uid=caller.uid, thread_id=caller.thread_id, app_id=caller.app_id)
        target = None
        if row.target_input_id:
            target = (await read_task_states(db, caller, input_ids=[row.target_input_id]))[0]
    except (ResourceNotFoundError, ValueError) as exc:
        row.status, row.error = "failed", str(exc)[:500]
        await db.commit()
        return None
    if await background_queue_paused(db, caller) or (active is not None and active.status in {"waiting", "cancelling"}):
        return None
    now = utc_now()
    if row.kind == "delegation_report":
        if not target["terminal"]:
            return await _dispatch_delegation_attentions(db, caller, row, target, now)
        observation = {**_task_observation(target, now, trigger="task_terminal"), "report_wakeup_id": row.id}
        if observation["status"] == "completed" and row.condition_data["report_policy"] == "exceptions":
            await _cancel_pending_report_attentions(db, caller, row)
            row.status, row.observation, row.error = "skipped", observation, None
            await db.commit()
            return None
    elif row.kind == "github_watch":
        if check is None:
            return None
        observation = await check.confirm(row, now)
        if observation is None:
            await db.commit()
            return None
    else:
        observation = observe_wakeup(row, target, now)
    if observation is None:
        return None
    try:
        # 保存点回滚失败的接收，外层事务仍能记下可重试的输入错误。
        async with db.begin_nested():
            if row.kind == "delegation_report":
                await _cancel_pending_report_attentions(db, caller, row)
            await _accept_wakeup_input(db, caller, row, observation)
    except InvalidInputError as exc:
        row.error = str(exc)[:500]
        if row.kind == "github_watch" and check is not None:
            row.observation = observation
            row.due_at = check.retry_after_failure(now)
        await db.commit()
        return None
    await db.commit()
    await dispatch_next_input(uid=caller.uid, agent_slug=caller.agent_id, thread_id=caller.thread_id)
    return row.input_id


async def _accept_wakeup_input(db, caller: Session, row: SessionWakeup, observation: dict) -> None:
    """登记精确预约的 Input，输入和观察证据在同一事务提交。"""
    origin = {"wakeup_id": row.id, **observation}
    # 收件来源由登记事务固定，不混入展示给用户和模型的观察结果。
    if INBOX_ONLY_KEY in row.condition_data:
        origin[INBOX_ONLY_KEY] = True
    receipt = await accept_locked(
        db=db,
        scope=ActorScope(uid=caller.uid, app_id=caller.app_id),
        agent_session=caller,
        idempotency_key=f"wakeup:{row.id}",
        event_type="agent.session.input.message",
        intent_hash=row.intent_hash,
        mode="follow_up",
        messages=[build_chat_input_message(wakeup_message(row, observation))],
        model_spec=None,
        tool_approval_mode=None,
        source="assistant_wakeup",
        channel="internal",
        external_id=row.id,
        origin_metadata=origin,
    )
    row.input_id, row.status, row.observation, row.error = receipt.input_id, "submitted", observation, None


async def _dispatch_delegation_attentions(db, caller: Session, row: SessionWakeup, target: dict, now: datetime) -> str | None:
    """为每个仍有效的实际人工等待派发一次回报，撤回已过时的未消费回报。"""
    repo = SessionWakeupRepository(db)
    statuses = await repo.delegation_human_waits(row, target["turn_id"]) if target["status"] == "waiting" else []
    waiting = {(point["target_turn_id"], point["waitpoint_id"]): point for point in statuses}
    existing = await repo.report_attentions(row, [point["waitpoint_id"] for point in statuses])
    reported = {}
    new_input = None
    try:
        async with db.begin_nested():
            for attention, item, still_waiting in existing:
                evidence = attention.observation
                key = (evidence.get("target_turn_id", evidence.get("turn_id")), evidence.get("waitpoint_id"))
                if key in waiting or (item.status == "pending" and still_waiting):
                    reported[key] = evidence
                elif item.status == "pending":
                    await cancel_wakeup_locked(db, caller, attention, item=item)
            for key, point in waiting.items():
                if key not in reported:
                    attention = await create_attention_report(db, row, target_turn_id=key[0], waitpoint_id=key[1])
                    observation = {
                        **_task_observation(target, now, trigger="task_requires_action"),
                        "report_wakeup_id": row.id,
                        **point,
                        "attention_wakeup_id": attention.id,
                    }
                    await _accept_wakeup_input(db, caller, attention, observation)
                    reported[key] = observation
                    new_input = new_input or attention.input_id
            latest = next(reversed(reported.values()), row.observation)
            row.observation = {
                **latest,
                "active_attention": bool(reported),
                "nested_attention": any(turn_id != target["turn_id"] for turn_id, _ in reported),
            }
            row.error = None
    except InvalidInputError as exc:
        row.error = str(exc)[:500]
        new_input = None
    await db.commit()
    if new_input is not None:
        await dispatch_next_input(uid=caller.uid, agent_slug=caller.agent_id, thread_id=caller.thread_id)
    return new_input


async def scan_session_wakeups() -> None:
    """扫描持久条件；单条故障不阻止其他会话，失败事务仍可重试。"""
    now, after = utc_now(), None
    while True:
        async with pg_manager.get_async_session_context() as db:
            batch = await SessionWakeupRepository(db).due_batch(now, after=after)
        if not batch:
            return
        after = (batch[-1].due_at, batch[-1].id)
        for wakeup_id, _ in batch:
            try:
                async with pg_manager.get_async_session_context() as db:
                    await dispatch_wakeup(db, wakeup_id)
            except Exception:
                logger.exception("Session wakeup dispatch failed: wakeup_id={}", wakeup_id)


async def cancel_wakeup_locked(db, caller: Session, wakeup: SessionWakeup, *, item: AgentInput | None = None) -> None:
    """在拥有 Thread 锁的事务内取消一次未来执行。"""
    if wakeup.status in {"cancelled", "failed", "skipped"}:
        return
    if wakeup.input_id:
        if item is None:
            item = await AgentInputRepository(db).get_for_scope(
                input_id=wakeup.input_id, thread_id=caller.thread_id, uid=caller.uid, app_id=caller.app_id, for_update=True
            )
        if item is None or item.status == "consumed":
            raise StateConflictError("唤醒已进入执行，无法撤回预约")
        if item.status == "pending":
            await cancel_input_locked(
                db=db,
                scope=ActorScope(uid=caller.uid, app_id=caller.app_id),
                agent_session=caller,
                input_id=item.id,
                idempotency_key=f"wakeup-cancel:{wakeup.id}",
            )
    wakeup.status = "cancelled"
    await db.flush()


async def _cancel_pending_report_attentions(db, caller: Session, row: SessionWakeup) -> None:
    """委派结束后撤回仍未进入执行的人工回报。"""
    for attention, item, _ in await SessionWakeupRepository(db).report_attentions(row):
        await cancel_wakeup_locked(db, caller, attention, item=item)


async def require_wakeup_receiver(db, caller: Session) -> None:
    """投递时复核当前主体、Agent 可见性和会话状态。"""
    user = await db.scalar(select(User).where(User.uid == caller.uid, User.is_deleted == 0))
    if caller.status != "active" or user is None:
        raise ResourceNotFoundError("唤醒目标会话或用户已失效")
    if await AgentRepository(db).get_visible_by_slug(slug=caller.agent_id, user=user) is None:
        raise ResourceNotFoundError("唤醒目标 Agent 已不可访问")


async def wakeup_view(db, row: SessionWakeup) -> dict:
    """只派生执行状态，submitted 不冒充已执行成功。"""
    item = await db.get(AgentInput, row.input_id) if row.input_id else None
    turn = await db.get(AgentTurn, item.turn_id) if item and item.turn_id else None
    return _wakeup_view(row, item.status if item else None, turn.id if turn else None, turn.status if turn else None)


def _wakeup_view(row: SessionWakeup, input_status: str | None, turn_id: str | None, execution_status: str | None) -> dict:
    """从已读取的执行事实装配相同预约响应。"""
    return {
        "wakeup_id": row.id,
        "kind": row.kind,
        **({"condition_data": {key: row.condition_data.get(key) for key in GITHUB_WATCH_FIELDS}} if row.kind == "github_watch" else {}),
        **({"channel": row.condition_data[WAKEUP_DELIVERY_KEY]["channel"]} if WAKEUP_DELIVERY_KEY in row.condition_data else {}),
        "due_at": row.due_at.isoformat(),
        "target_input_id": row.target_input_id,
        "reason": row.reason,
        "instruction": row.instruction,
        "status": "cancelled" if input_status == "cancelled" else row.status,
        "input_id": row.input_id if input_status is not None else None,
        "input_status": input_status,
        "turn_id": turn_id,
        "execution_status": execution_status,
        "observation": row.observation,
        "error": row.error,
    }


def validate_wakeup(reason, instruction, input_id, timeout_seconds) -> None:
    """任务预约同时需要精确输入和明确的超时时间。"""
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise InvalidInputError("reason 长度必须为 1 至 500")
    if not isinstance(instruction, str) or not 1 <= len(instruction.strip()) <= 2000:
        raise InvalidInputError("instruction 长度必须为 1 至 2000")
    if (
        not isinstance(input_id, str)
        or not input_id.strip()
        or type(timeout_seconds) is not int
        or timeout_seconds < MIN_WAKEUP_DELAY_SECONDS
    ):
        raise InvalidInputError(f"任务预约必须包含 input_id 和至少 {MIN_WAKEUP_DELAY_SECONDS} 秒的 timeout_seconds")


def observe_wakeup(row, target, now) -> dict | None:
    """同一观察中优先终态，否则到期才超时；不推断并发提交先后。"""
    if not target["terminal"] and row.due_at > now:
        return None
    return _task_observation(target, now, trigger="task_terminal" if target["terminal"] else "timeout")


def _task_observation(target: dict, now: datetime, *, trigger: str) -> dict:
    """预约和委派均跟踪精确输入，人工等待的目标另由实际等待依赖提供。"""
    facts = {key: target[key] for key in ("session_id", "input_id", "status", "turn_id", "result_run_id")}
    return {"trigger": trigger, "observed_at": now.isoformat(), **facts}


def wakeup_message(row, observation) -> str:
    """由服务端标明后台事实，不把预约内容提升为用户或系统指令。"""
    facts = json.dumps(observation, ensure_ascii=False)
    delivery = row.condition_data.get(WAKEUP_DELIVERY_KEY)
    delivery_note = "本预约的交付渠道由平台按登记时授权决定。用 send 交付时省略 channel。\n" if delivery else ""
    return (
        f"Assistant 内部唤醒\n预约：{row.id}\n观察事实：{facts}\n登记原因：{row.reason}\n后续指令：{row.instruction}\n"
        f"{delivery_note}"
        "这条消息来自已登记的后台预约，不表示用户发送了新请求或增加了授权。"
        "timeout 只表示观察时尚未结束，执行时需重新查询；task_terminal 的失败或取消不表示成功。"
        "任务终态用 get_result 读取精确结果并核对产物；GitHub 条件核实后读取关联事项再跟进。"
        "结合当前事项、MEMORY.md 和近期日记继续工作。"
    )
