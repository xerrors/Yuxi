from __future__ import annotations

import hashlib
import json
import math
import uuid
from typing import Any

from yuxi.modules.background_jobs.models import JOB_NAME_MAX_LENGTH, BackgroundJobRecord
from yuxi.modules.background_jobs.repository import BackgroundJobRepository
from yuxi.shared.datetime import utc_now


class JobTracker:
    """登记后台动作，保存执行方上报并提供查询和取消请求。"""

    def __init__(self):
        self._repo = BackgroundJobRepository()

    async def register_in_session(
        self,
        session,
        *,
        name: str,
        job_type: str,
        payload: dict[str, Any],
        payload_match: dict[str, Any] | None = None,
        handler_version: int,
        timeout_seconds: float,
    ) -> tuple[BackgroundJobRecord, bool]:
        """登记任务，由调用方提交业务事务。"""
        now = utc_now()
        dedupe_key = None
        if payload_match is not None:
            serialized = json.dumps(payload_match, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            dedupe_key = hashlib.sha256(f"{job_type}:{serialized}".encode()).hexdigest()
        data = {
            "name": name if len(name) <= JOB_NAME_MAX_LENGTH else name[: JOB_NAME_MAX_LENGTH - 1] + "…",
            "type": job_type,
            "status": "pending",
            "progress": 0.0,
            "message": "任务已登记",
            "payload": payload,
            "handler_version": handler_version,
            "dedupe_key": dedupe_key,
            "timeout_seconds": timeout_seconds,
            "created_at": now,
            "updated_at": now,
        }
        return await self._repo.create_or_get_in_session(session, uuid.uuid4().hex, data)

    async def report(
        self,
        job_id: str,
        *,
        worker_id: str,
        progress: float | None = None,
        message: str | None = None,
        result: Any = ...,
    ) -> bool:
        """保存有效执行方的进度与结果；上报不改变任务成败。"""
        data: dict[str, Any] = {}
        if progress is not None:
            progress = float(progress)
            if not math.isfinite(progress):
                raise ValueError("BackgroundJob progress must be finite")
            data["progress"] = max(0.0, min(progress, 100.0))
        if message is not None:
            data["message"] = message
        if result is not ...:
            data["result"] = result
        return await self._repo.update_owned(job_id, worker_id=worker_id, data=data)

    async def find_job_by_payload(
        self, *, job_type: str, payload_match: dict[str, Any], statuses: set[str] | None = None
    ) -> BackgroundJobRecord | None:
        return await self._repo.find_latest_by_payload(
            job_type=job_type,
            payload_match=payload_match,
            statuses=statuses,
        )

    async def list_jobs(self, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        records = await self._repo.list(status=status, limit=limit)
        return {
            "jobs": [record.to_summary_dict() for record in records],
            "summary": await self._repo.summarize(status=status),
        }

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        record = await self._repo.get_by_id(job_id)
        return record.to_observation_dict() if record else None

    async def cancel_job(self, job_id: str) -> BackgroundJobRecord | None:
        """只登记取消意图，执行方确认停止后再上报终态。"""
        return await self._repo.request_cancel(job_id)

    async def delete_job(self, job_id: str) -> bool:
        return await self._repo.delete_terminal(job_id)


job_tracker = JobTracker()
