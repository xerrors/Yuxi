"""Input 与控制命令共用的幂等键、指纹及回执比较。"""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.inputs import AgentInputReceipt
from yuxi.modules.agents.repositories.input_receipt import AgentInputReceiptRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.shared.errors import InvalidInputError, StateConflictError
from yuxi.shared.hashing import hashstr, json_intent_hash


def tool_idempotency_key(key: str, *, max_length: int = 128) -> str:
    """保留历史工具键；超出持久列宽时对含作用域的完整键取摘要。"""
    if len(key) <= max_length:
        return key
    return f"tool-sha256:{hashstr(key)}"


def require_idempotency_key(key: str) -> None:
    """接收边界校验客户端幂等键，保持原长度语义。"""
    if not isinstance(key, str) or not 1 <= len(key) <= 128:
        raise InvalidInputError("Idempotency-Key 长度必须为 1 至 128")


def input_intent_hash(*parts) -> str:
    """输入和交互响应保留原字符串适配及顺序指纹。"""
    return json_intent_hash(parts, default=str)


def control_intent_hash(*parts) -> str:
    """控制命令保留原严格 JSON 指纹。"""
    return json_intent_hash(parts)


def require_receipt_replay(receipt: AgentInputReceipt, event_type: str, intent_hash: str) -> None:
    """仅同一命令与同一规范意图可以重放。"""
    if receipt.event_type != event_type or receipt.intent_hash != intent_hash:
        raise StateConflictError("Idempotency-Key 已用于其他输入")


@dataclass(frozen=True, slots=True)
class ReceiptIntent:
    """同一次接收的重放检查与写入共用原始键、事件类型和指纹。"""

    idempotency_key: str
    event_type: str
    intent_hash: str

    async def replay(self, db: AsyncSession, scope: ActorScope, thread_id: str) -> AgentInputReceipt | None:
        """每次都查询数据库，锁后复查才能看到等待期间提交的回执。"""
        existing = await AgentInputReceiptRepository(db).get_for_scope(
            uid=scope.uid, app_id=scope.app_id, thread_id=thread_id, idempotency_key=self.idempotency_key
        )
        if existing is not None:
            require_receipt_replay(existing, self.event_type, self.intent_hash)
        return existing

    async def record(
        self,
        db: AsyncSession,
        scope: ActorScope,
        thread_id: str,
        *,
        input_id: str | None = None,
        turn_id: str | None = None,
        run_id: str | None = None,
    ) -> AgentInputReceipt:
        """沿用接收事务。调用方负责提交和提交后的投递。"""
        return await AgentInputReceiptRepository(db).create(
            receipt_id=str(uuid.uuid4()),
            uid=scope.uid,
            app_id=scope.app_id,
            thread_id=thread_id,
            idempotency_key=self.idempotency_key,
            event_type=self.event_type,
            intent_hash=self.intent_hash,
            input_id=input_id,
            turn_id=turn_id,
            run_id=run_id,
        )


def accepted_input(receipt: AgentInputReceipt) -> dict:
    """返回首次接收时固定的目标，输入的执行归属另行查询。"""
    return {
        "event_id": receipt.id,
        "input_id": receipt.input_id,
        "thread_id": receipt.thread_id,
        "turn_id": receipt.turn_id,
        "run_id": receipt.run_id,
        "status": "accepted",
    }
