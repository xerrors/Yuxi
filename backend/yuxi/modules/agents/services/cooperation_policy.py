"""会话协作的通用委派策略协议。

具体 Agent 后端可以实现委派的回执、交接和交付策略。通用协作服务只依赖该协议，
不直接知道某个产品后端的业务规则。
"""

from __future__ import annotations

from typing import Any, Protocol


class CooperationDelegation(Protocol):
    """一项协作输入的幂等和交付策略。"""

    def intent_hash(self, intent: str, *, mode: str) -> str:
        """返回包含策略参数的幂等指纹。"""

    async def replay(self, db: Any, run: Any, receipt: Any, *, intent: str, accepted_intent: str) -> dict:
        """从已有回执重放结果。"""

    async def prepare(self, db: Any, run: Any, target: Any, content: str, *, creating: bool) -> tuple[str, dict | None]:
        """在接收输入前准备正文和外部交付。"""

    async def accepted(self, db: Any, run: Any, receipt: Any, delivery: dict | None = None) -> dict:
        """将已接收事实投影为工具结果。"""


class DefaultCooperationDelegation:
    """普通 Agent 的无附加策略。"""

    def intent_hash(self, intent: str, *, mode: str) -> str:
        return intent

    async def replay(self, db: Any, run: Any, receipt: Any, *, intent: str, accepted_intent: str) -> dict:
        from yuxi.modules.agents.receipts import require_receipt_replay

        require_receipt_replay(receipt, "agent.session.input.message", accepted_intent)
        return self._receipt(receipt)

    async def prepare(self, db: Any, run: Any, target: Any, content: str, *, creating: bool) -> tuple[str, dict | None]:
        return content, None

    async def accepted(self, db: Any, run: Any, receipt: Any, delivery: dict | None = None) -> dict:
        return self._receipt(receipt)

    @staticmethod
    def _receipt(receipt: Any) -> dict:
        return {"thread_id": receipt.thread_id, "input_id": receipt.input_id}
