"""把本人事项关联和公开 GitHub 条件检查接入既有会话唤醒。"""

import asyncio
from dataclasses import dataclass
from datetime import datetime

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.models.wakeups import SessionWakeup
from yuxi.modules.assistant.repositories.wakeups import SessionWakeupRepository
from yuxi.modules.assistant.workboard.files import read_workboard_file
from yuxi.modules.extensions.triggers.github_watch import WATCH_CONDITIONS, WATCH_RETRY, GitHubWatchBatch, GitHubWatchResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError
from yuxi.shared.github import github_reference


def github_watch_condition(task_id: str, ref: str, when: str) -> dict:
    """规范化新预约和存量预约使用的同一条目身份。"""
    if when not in WATCH_CONDITIONS or not isinstance(task_id, str) or not 1 <= len(task_id) <= 64:
        raise InvalidInputError("请指定事项及有效的跟进条件")
    try:
        repository, number = github_reference(ref)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc
    return {"task_id": task_id, "ref": f"github:{repository}#{number}", "when": when}


def _task_is_open(uid: str, condition: dict) -> bool:
    """只承认本人未结事项上仍存在的精确关联，额外交付字段不参与匹配。"""
    if not isinstance(condition, dict):
        raise ValueError("GitHub 跟进预约条件损坏")
    checked = github_watch_condition(condition.get("task_id"), condition.get("ref"), condition.get("when"))
    try:
        item = read_workboard_file(uid, checked["task_id"])
    except FileNotFoundError:
        return False
    return item["status"] not in {"done", "cancelled"} and any(ref.lower() == checked["ref"] for ref in item["refs"])


async def require_github_task(uid: str, condition: dict) -> None:
    """只有已核实的事项关联才可登记，普通引用本身不触发跟进。"""
    try:
        allowed = await asyncio.to_thread(_task_is_open, uid, condition)
    except (ValueError, OSError) as exc:
        raise InvalidInputError("无法读取事项文件，请先修正文件再登记跟进") from exc
    if not allowed:
        raise InvalidInputError("请先在未结事项的 refs 加上该 GitHub 引用")


@dataclass(frozen=True, slots=True)
class GitHubWatchCheck:
    """锁外观察绑定原用户、预约条件和到期时刻，锁内复核后才能接收后续输入。"""

    wakeup_id: str
    uid: str
    due_at: datetime
    condition: dict
    result: GitHubWatchResult | None

    async def confirm(self, row: SessionWakeup, now: datetime) -> dict | None:
        """竞争、撤回或改绑后丢弃旧结果，暂时故障保留上次确证的状态。"""
        if (
            row.id != self.wakeup_id
            or row.uid != self.uid
            or row.due_at != self.due_at
            or row.due_at > now
            or row.condition_data != self.condition
        ):
            return None
        try:
            allowed = await asyncio.to_thread(_task_is_open, row.uid, row.condition_data)
        except (InvalidInputError, ValueError, OSError):
            row.error, row.due_at = "事项文件暂不可读，修复后继续检查", now + WATCH_RETRY
            return None
        if not allowed:
            row.status, row.error = "cancelled", "事项已关闭或已移除这项 GitHub 关联"
            return None
        result = self.result
        if result is None:
            return None
        if result.observation is not None:
            row.observation = {"task_id": self.condition["task_id"], "ref": self.condition["ref"], **result.observation}
        row.error = result.error
        if result.outcome == "matched":
            return {**row.observation, "trigger": "github_condition"}
        row.status = result.outcome
        if result.retry_at is not None:
            row.due_at = result.retry_at
        return None

    @staticmethod
    def retry_after_failure(now: datetime) -> datetime:
        """命中后的 Input 接收失败沿用同一重试间隔。"""
        return now + WATCH_RETRY


async def scan_github_watches(batch: GitHubWatchBatch | None = None) -> None:
    """在事务外检查一批条目，单条故障不阻断其他预约。"""
    from yuxi.modules.assistant.services.wakeups import dispatch_wakeup

    async with pg_manager.get_async_session_context() as db:
        candidates = await SessionWakeupRepository(db).due_github_watches(utc_now(), limit=6)
    batch = batch or GitHubWatchBatch()
    batch.start_page()
    for wakeup_id, uid, due_at, condition in candidates:
        try:
            result = None
            try:
                if await asyncio.to_thread(_task_is_open, uid, condition):
                    result = await batch.check(condition["ref"], condition["when"])
            except (InvalidInputError, ValueError, OSError):
                # 接收事务再次核对工作文件，并持久化无法读取的原因。
                pass
            check = GitHubWatchCheck(wakeup_id, uid, due_at, condition, result)
            async with pg_manager.get_async_session_context() as db:
                await dispatch_wakeup(db, wakeup_id, check=check)
        except Exception:
            logger.exception("GitHub watch dispatch failed: wakeup_id={}", wakeup_id)
