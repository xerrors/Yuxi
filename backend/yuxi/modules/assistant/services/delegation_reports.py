"""助理委派回报沿用精确输入、唤醒与来源链路。"""

import uuid
from dataclasses import dataclass

from yuxi.bootstrap.capabilities import assistant_enabled
from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.models.inputs import AgentInputReceipt
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.receipts import control_intent_hash, require_receipt_replay, tool_idempotency_key
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.agents.models.wakeups import SessionWakeup
from yuxi.modules.assistant.models.wakeups import DelegationReportPolicy
from yuxi.modules.assistant.repositories.outbox import WAKEUP_DELIVERY_KEY, inherit_wakeup_route
from yuxi.modules.assistant.repositories.wakeups import SessionWakeupRepository
from yuxi.modules.assistant.services.handoff import AssistantHandoff, prepare_handoff
from yuxi.modules.channels.registry import DeliveryChannel
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, ResourceNotFoundError

DELEGATION_REPORT_REASON = "委派任务自动回报"
DELEGATION_REPORT_INSTRUCTION = "用精确 input_id 读取当前结果，核对原要求、实际交付物与验证证据后处理。"


@dataclass(frozen=True, kw_only=True)
class DelegationOptions:
    """助理在新派和接续入口确定的回报与交接要求。"""

    report_policy: DelegationReportPolicy | None = None
    report_channel: DeliveryChannel | None = None
    handoff: AssistantHandoff | None = None

    @property
    def automatic(self) -> bool:
        """只有实际登记自动回报的策略可以绑定渠道。"""
        return self.report_policy in ("all", "exceptions")

    def intent_hash(self, intent: str, *, mode: str) -> str:
        """校验选项组合，沿用首次接收的指纹顺序以兼容原回执。"""
        if self.report_policy is not None:
            if self.report_policy not in ("all", "exceptions", "silent") or mode != "follow_up":
                raise InvalidInputError("只有 Follow Up 支持 all、exceptions 或 silent 回报策略")
            intent = control_intent_hash(intent, self.report_policy)
        if self.report_channel is not None:
            if not self.automatic:
                raise InvalidInputError("只有启用自动回报才可以指定回报渠道")
            intent = control_intent_hash(intent, self.report_channel)
        if self.handoff is not None:
            if mode != "follow_up":
                raise InvalidInputError("交接只支持独立委派和接续任务")
            intent = control_intent_hash(intent, self.handoff.model_dump(mode="json"))
        return intent

    async def replay(self, db, run: AgentRun, receipt: AgentInputReceipt, *, intent: str, accepted_intent: str) -> dict:
        """重放只读原回执和回报。升级前的默认委派不补登记，也不再读取交接材料。"""
        legacy = self.report_policy == "all" and self.report_channel is None and self.handoff is None and receipt.intent_hash == intent
        require_receipt_replay(receipt, "agent.session.input.message", intent if legacy else accepted_intent)
        if legacy:
            return DelegationOptions()._receipt(receipt)
        wakeup = await SessionWakeupRepository(db).find_call(run.thread_id, receipt.idempotency_key) if self.automatic else None
        return self._receipt(receipt, wakeup)

    async def prepare(self, db, run: AgentRun, target: Session, content: str, *, creating: bool) -> tuple[str, dict | None]:
        """在首次接收前核对回报目的地和交付授权，按需展开交接材料。"""
        if self.automatic:
            await require_delegation_report_source(db, uid=run.uid, thread_id=run.thread_id, app_id=run.app_id)
            if target.thread_id == run.thread_id:
                raise InvalidInputError("不能为助理主会话自身的输入登记委派回报")
        delivery = None
        if self.report_channel is not None:
            from yuxi.modules.assistant.services.delivery import authorize_wakeup_delivery

            delivery = await authorize_wakeup_delivery(db, run, self.report_channel)
        if self.handoff is not None:
            content = await prepare_handoff(db, run=run, target=target, spec=self.handoff, creating=creating, content=content)
        return content, delivery

    async def accepted(self, db, run: AgentRun, receipt: AgentInputReceipt, delivery: dict | None = None) -> dict:
        """与委派 Input 同事务登记自动回报，沿用原回执和来源渠道，不消耗自主预约额度。"""
        if not self.automatic:
            return self._receipt(receipt)
        from yuxi.modules.assistant.services.delivery import inherit_route

        report = SessionWakeup(
            id=str(uuid.uuid4()),
            thread_id=run.thread_id,
            uid=run.uid,
            app_id=run.app_id,
            kind="delegation_report",
            due_at=utc_now(),
            target_input_id=receipt.input_id,
            condition_data={"report_policy": self.report_policy, **({WAKEUP_DELIVERY_KEY: delivery} if delivery is not None else {})},
            reason=DELEGATION_REPORT_REASON,
            instruction=DELEGATION_REPORT_INSTRUCTION,
            idempotency_key=receipt.idempotency_key,
            intent_hash=receipt.intent_hash,
        )
        db.add(report)
        await db.flush()
        await inherit_route(db, run, report)
        return self._receipt(receipt, report)

    def _receipt(self, receipt: AgentInputReceipt, wakeup: SessionWakeup | None = None) -> dict:
        result = {"thread_id": receipt.thread_id, "input_id": receipt.input_id}
        if self.report_policy is not None:
            result.update(report_policy=self.report_policy, report_wakeup_id=wakeup.id if wakeup else None)
        if self.report_channel is not None:
            result["report_channel"] = self.report_channel
        return result


async def try_report_delegation(*, turn_id: str | None = None, input_id: str | None = None) -> None:
    """仅在状态提交后触发。与补扫共用锁内裁决和接收事务，通知失败不改变原任务的结算。"""
    from yuxi.modules.assistant.services.wakeups import dispatch_wakeup

    if not assistant_enabled():
        return
    try:
        async with pg_manager.get_async_session_context() as db:
            reports = await SessionWakeupRepository(db).affected_delegations(turn_id=turn_id, input_id=input_id)
    except Exception:
        logger.exception("委派回报定位失败，等待补扫")
        return
    for report_id in reports:
        try:
            async with pg_manager.get_async_session_context() as db:
                await dispatch_wakeup(db, report_id)
        except Exception:
            logger.exception("委派回报接收失败，等待补扫：wakeup_id={}", report_id)


async def require_delegation_report_source(db, *, uid: str, thread_id: str, app_id: str | None) -> None:
    """自动回报只送回原主体登记的助理主会话。"""
    binding = await db.get(Assistant, uid)
    if binding is None or binding.main_thread_id != thread_id or app_id is not None:
        raise ResourceNotFoundError("只有本人助理主会话可以登记和接收委派自动回报")


async def create_attention_report(db, row: SessionWakeup, *, target_turn_id: str, waitpoint_id: str) -> SessionWakeup:
    """人工等待是当次独立回报，保留原订阅以跟进后续等待与终态。"""
    delivery = row.condition_data.get(WAKEUP_DELIVERY_KEY)
    attention = SessionWakeup(
        id=str(uuid.uuid4()),
        thread_id=row.thread_id,
        uid=row.uid,
        app_id=row.app_id,
        kind="delegation_attention",
        due_at=utc_now(),
        condition_data={"report_wakeup_id": row.id, **({WAKEUP_DELIVERY_KEY: delivery} if delivery is not None else {})},
        reason="委派任务等待人工处理",
        instruction="按原委派 input_id 核对任务，再用 target_turn_id 核对实际人工等待，仅将仍有效的问题或审批交由用户处理。",
        idempotency_key=tool_idempotency_key(f"delegation-attention:{row.id}:{target_turn_id}:{waitpoint_id}", max_length=160),
        intent_hash=row.intent_hash,
    )
    db.add(attention)
    await inherit_wakeup_route(db, row.id, attention.id)
    return attention
