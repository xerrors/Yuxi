"""Model AIMessage 生命周期审计 Repository。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.messages import MODEL_AUDIT_MESSAGE_TYPE, Message
from yuxi.modules.agents.repositories.runs import AgentRunRepository


class ModelMessageAuditRepository:
    """以当前 Run lease 为边界持久化 Model 生命周期。"""

    def __init__(self, db_session: AsyncSession):
        self.db = db_session
        self.run_repo = AgentRunRepository(db_session)

    async def start(
        self,
        *,
        run_id: str,
        thread_id: str,
        worker_id: str,
        operation_id: str,
        sequence: int,
        started_at: datetime,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[Message, bool]:
        """幂等创建 running AIMessage，并返回是否首次创建。"""
        normalized_operation_id = operation_id.strip()
        if not normalized_operation_id:
            raise ValueError("Model operation_id 不能为空")
        if sequence < 0:
            raise ValueError("Model sequence 不能为负数")

        run = await self.run_repo.lock_output_persistence(
            run_id,
            worker_id=worker_id,
            thread_id=thread_id,
        )
        if run is None:
            raise ValueError(f"AgentRun 不存在: {run_id}")

        existing = await self._get(run_id, normalized_operation_id)
        if existing is not None:
            self._require_same_owner(existing, session_record_id=run.session_record_id, turn_id=run.turn_id)
            self._require_same_start(existing, sequence=sequence)
            return existing, False

        message = Message(
            session_record_id=run.session_record_id,
            role="assistant",
            content="",
            message_type=MODEL_AUDIT_MESSAGE_TYPE,
            extra_metadata=dict(metadata or {}),
            run_id=run.id,
            turn_id=run.turn_id,
            delivery_status="complete",
            operation_id=normalized_operation_id,
            started_at=started_at,
            sequence=sequence,
            execution_status="running",
        )
        self.db.add(message)
        await self.db.flush()
        await self.db.refresh(message)
        return message, True

    async def finish(
        self,
        *,
        run_id: str,
        thread_id: str,
        worker_id: str,
        operation_id: str,
        content: str,
        finished_at: datetime,
        duration_ms: int | None,
        usage: dict[str, Any] | None,
        metadata: dict[str, Any] | None = None,
    ) -> Message:
        """完成同一 AIMessage；重复 finish 只接受相同业务结果。"""
        normalized_operation_id = operation_id.strip()
        if not normalized_operation_id:
            raise ValueError("Model operation_id 不能为空")
        if duration_ms is not None and duration_ms < 0:
            raise ValueError("Model duration_ms 不能为负数")

        run = await self.run_repo.lock_output_persistence(
            run_id,
            worker_id=worker_id,
            thread_id=thread_id,
        )
        if run is None:
            raise ValueError(f"AgentRun 不存在: {run_id}")

        message = await self._get(run_id, normalized_operation_id)
        if message is None:
            raise ValueError("Model finish 缺少对应的 start 事实")
        self._require_same_owner(message, session_record_id=run.session_record_id, turn_id=run.turn_id)

        normalized_usage = dict(usage) if isinstance(usage, dict) else None
        if message.execution_status == "completed":
            if message.content != content or message.usage != normalized_usage:
                raise ValueError("已完成 Model 审计事实不能被不同结果覆盖")
            return message
        if message.execution_status != "running":
            raise ValueError(f"Model 审计事实不能从 {message.execution_status} 转为 completed")

        message.content = content
        message.finished_at = finished_at
        message.duration_ms = duration_ms
        message.execution_status = "completed"
        message.usage = normalized_usage
        message.extra_metadata = {**dict(message.extra_metadata or {}), **dict(metadata or {})}
        await self.db.flush()
        await self.db.refresh(message)
        return message

    async def get(self, *, run_id: str, operation_id: str) -> Message | None:
        """按同一 Run 的稳定来源键读取审计消息。"""
        return await self._get(run_id, operation_id)

    async def list_for_run(self, run_id: str) -> list[Message]:
        """返回 Run 的 Model 时间线，包括已发布为普通历史的最终消息。"""
        result = await self.db.execute(
            select(Message)
            .where(
                Message.run_id == run_id,
                Message.operation_id.is_not(None),
                Message.role == "assistant",
            )
            .order_by(Message.sequence.asc(), Message.id.asc())
        )
        return list(result.scalars().all())

    async def save_stream_metrics(self, *, run_id: str, thread_id: str, worker_id: str, samples: dict[str, dict[str, int | str]]) -> None:
        """按回调 ID 将成功样本绑定到同一 Run 和会话的已完成审计。"""
        run = await self.run_repo.lock_output_persistence(run_id, thread_id=thread_id, worker_id=worker_id)
        if run is None:
            raise ValueError(f"AgentRun 不存在: {run_id}")
        messages = await self.db.scalars(
            select(Message).where(
                Message.run_id == run_id,
                Message.session_record_id == run.session_record_id,
                Message.turn_id == run.turn_id,
                Message.role == "assistant",
                Message.operation_id.is_not(None),
                Message.execution_status == "completed",
                Message.extra_metadata["model_run_id"].as_string().in_(samples.keys()),
            )
        )
        for message in messages:
            metadata = message.extra_metadata
            message.extra_metadata = {**metadata, "model_stream_metrics": samples[metadata["model_run_id"]]}

    async def session_stream_metrics(self, session_record_id: int) -> dict[str, Any]:
        """聚合会话和各配置模型的 TTFT，以及调用起点到最后一帧生成的 TPS。"""
        sample = Message.extra_metadata["model_stream_metrics"]
        model_spec = sample["model_spec"].as_string()
        ttft = sample["ttft_ns"].as_string().cast(BigInteger)
        generation = sample["generation_ns"].as_string().cast(BigInteger)
        tokens = sample["output_tokens"].as_string().cast(BigInteger)
        # 缺 generation_ns 时和为 NULL，该次调用的 ttft 不进入 TPS 分母。
        window = ttft + generation
        rows = (
            await self.db.execute(
                select(
                    model_spec,
                    func.grouping(model_spec),
                    func.avg(ttft),
                    func.count(ttft),
                    func.sum(window),
                    func.sum(tokens),
                    func.count(generation),
                )
                .where(
                    Message.session_record_id == session_record_id,
                    Message.role == "assistant",
                    Message.operation_id.is_not(None),
                    Message.execution_status == "completed",
                    ttft.is_not(None),
                )
                .group_by(func.rollup(model_spec))
            )
        ).all()
        models = {}
        summary = {
            "average_ttft_ms": None,
            "ttft_samples": 0,
            "output_tokens_per_second": None,
            "tps_samples": 0,
        }
        # 旧样本参与会话汇总，但没有足够信息归入某个配置模型。
        for spec, is_summary, ttft_ns, ttft_samples, window_ns, output_tokens, tps_samples in rows:
            metrics = {
                "average_ttft_ms": float(ttft_ns) / 1_000_000 if ttft_ns is not None else None,
                "ttft_samples": ttft_samples,
                "output_tokens_per_second": float(output_tokens * 1_000_000_000 / window_ns) if window_ns else None,
                "tps_samples": tps_samples,
            }
            if is_summary:
                summary = metrics
            elif spec:
                models[spec] = metrics
        return {"models": models, "summary": summary}

    async def _get(self, run_id: str, operation_id: str) -> Message | None:
        result = await self.db.execute(
            select(Message).where(
                Message.run_id == run_id,
                Message.operation_id == operation_id,
                Message.role == "assistant",
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _require_same_owner(message: Message, *, session_record_id: int, turn_id: str) -> None:
        if (
            message.session_record_id != session_record_id
            or message.turn_id != turn_id
            or message.role != "assistant"
            or message.message_type != MODEL_AUDIT_MESSAGE_TYPE
        ):
            raise ValueError("Model 审计消息必须属于同一 Turn 和 agent_session")

    @staticmethod
    def _require_same_start(message: Message, *, sequence: int) -> None:
        """确保重放的 Model start 没有改写已持久化顺序。"""
        if message.sequence != sequence:
            raise ValueError("重复 Model start 与已持久化 sequence 不一致")
