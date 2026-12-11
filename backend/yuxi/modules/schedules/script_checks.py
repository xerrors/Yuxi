"""执行计划脚本检查，并按结果登记是否触发。"""

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.sandbox.environment import get_sandbox_provider
from yuxi.modules.schedules.check_transport import (
    SCRIPT_MAX_BYTES,
    SCRIPT_OUTPUT_BYTES,
    SCRIPT_TIMEOUT_SECONDS,
    request_schedule_check,
    schedule_check_argv,
)
from yuxi.modules.schedules.repository import ScheduledAgentRepository
from yuxi.modules.schedules.script_check_authorization import resolve_authorized_check_uid
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError, StateConflictError
from yuxi.shared.hashing import json_intent_hash

if TYPE_CHECKING:
    from yuxi.workers.background_job_context import BackgroundJobContext

RESULT_HEADER = "YUXI_CHECK_RESULT_V1"


class ScriptEvent(BaseModel):
    """可重放外部事件的稳定身份及正文。"""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=512)
    content: str = Field(min_length=1, max_length=16_000)


class ScriptResult(BaseModel):
    """有状态脚本可同时提交游标与至多一条事件。"""

    model_config = ConfigDict(extra="forbid")
    cursor: JsonValue
    event: ScriptEvent | None = None


async def run_script_check_job(context: "BackgroundJobContext") -> dict:
    """只读取本人授权路径；脚本在实际沙盒进程内执行。"""
    try:
        script, digest = await read_check_script(context.payload["uid"], context.payload["path"])
    except InvalidInputError as exc:
        return {"error": exc.message}
    if digest != context.payload["digest"]:
        return {"error": "检查脚本内容已更改，请重新保存脚本路径"}
    await context.raise_if_cancelled()
    async with pg_manager.get_async_session_context() as db:
        locked = await ScheduledAgentRepository(db).lock_occurrence(context.payload["run_id"])
        if locked is None or not _check_allowed(*locked, context.payload):
            return {"error": "计划已结束、暂停或检查脚本已更改"}
    try:
        output, exit_code, truncated = await execute_script_check(context, script)
    except Exception:
        return {"error": "沙盒执行失败，请检查运行环境"}
    if exit_code != 0:
        return {"error": f"检查脚本退出码 {exit_code}"}
    if truncated:
        return {"error": "检查脚本输出超出大小限制"}
    return parse_check_output(output)


def parse_check_output(output: str) -> dict:
    """空正文跳过，普通文本直接触发，结构化输出允许原子保存游标。"""
    output = output.strip().replace("\0", "\ufffd")
    header, _, payload = output.partition("\n")
    if header != RESULT_HEADER:
        return {"content": output} if len(output) <= 16_000 else {"error": "检查脚本正文超出大小限制"}
    try:
        result = ScriptResult.model_validate_json(payload, strict=True)
        if len(json.dumps(result.cursor, allow_nan=False).encode()) > 8192:
            raise ValueError("cursor too large")
        if result.event and not result.event.content.strip():
            raise ValueError("blank event")
    except ValueError:
        return {"error": "检查脚本返回了无效的事件或游标"}
    data = {"cursor": result.cursor}
    if result.event:
        data.update(event_id=result.event.id, content=result.event.content)
    return data


async def finish_schedule_script(db, check, *, result: dict) -> None:
    """持有计划行锁登记命中与游标；重复事件不占触发次数。"""
    repo = ScheduledAgentRepository(db)
    locked = await repo.lock_occurrence(check.payload["run_id"])
    if locked is None:
        return
    user, job, run = locked
    if run.status == "check_cancelling":
        run.status = "check_cancelled"
        return
    if run.status != "checking":
        return
    now = utc_now()
    if not _check_allowed(user, job, run, check.payload):
        run.status = "check_cancelled"
        run.error_message = "计划已结束、暂停或检查脚本已更改"
        return
    job.last_checked_at = now
    job.check_error = result.get("error")
    if job.check_error:
        run.status = "check_failed"
        run.error_message = job.check_error
        return
    if "cursor" in result:
        job.check_cursor = result["cursor"]
    if not result.get("content"):
        run.status = "check_skipped"
        run.error_message = "条件未命中"
        return
    if "event_id" in result:
        key = f"script:{json_intent_hash(result['event_id'])}"
        if await repo.has_occurrence(job.id, key):
            run.status = "check_skipped"
            run.error_message = "外部事件已触发"
            return
        run.occurrence_key = key
    else:
        run.occurrence_key = f"script:occurrence:{run.id}"
    job.register_trigger(run)
    run.script_event_content = result["content"]
    # 已提交的触发由现有恢复扫描领取，无需等待派发中断的宽限时间。
    run.retry_after = now


async def fail_schedule_script(db, check, error: str) -> None:
    """后台作业失联、取消或超时后收敛检查记录。"""
    await finish_schedule_script(db, check, result={"error": "脚本检查未完成，请查看运行环境"})


def _check_allowed(user, job, run, payload: dict) -> bool:
    """同时约束沙盒入口和触发登记，防止旧配置的检查结果生效。"""
    return (
        not user.is_deleted
        and str(user.uid) == payload["uid"]
        and run.status == "checking"
        and (job.check_script_path, job.check_script_digest) == (payload["path"], payload["digest"])
        and job.can_trigger(utc_now(), manual=run.trigger == "manual")
    )


async def read_check_script(uid: str, path: str) -> tuple[str, str]:
    """从个人 Workspace 读取有界脚本，返回正文和执行摘要。"""
    try:
        source = await asyncio.to_thread(Workspace(uid).read_authorized_file, "/" + path, SCRIPT_MAX_BYTES)
        script = source.decode()
        if "\0" in script:
            raise ValueError("脚本包含 NUL")
    except FileNotFoundError:
        raise InvalidInputError("找不到检查脚本") from None
    except (OSError, ValueError):
        raise InvalidInputError("无法读取检查脚本，请核对路径、编码和文件大小") from None
    return script, hashlib.sha256(source).hexdigest()


async def execute_script_check(context: "BackgroundJobContext", script: str) -> tuple[str, int, bool]:
    """按部署选择计划检查入口，由实际执行方复核租约。"""
    environment = get_sandbox_provider()
    cursor = context.payload["cursor"]
    scheduled_for = context.payload["scheduled_for"]
    if environment.backend == "container":
        return await request_schedule_check(
            environment.client,
            check_job_id=context.job_id,
            worker_id=context.worker_id,
            script=script,
            cursor=cursor,
            scheduled_for=scheduled_for,
        )

    uid = context.payload["uid"]
    script_digest = hashlib.sha256(script.encode()).hexdigest()

    def require_execution_permission() -> None:
        """核对作业租约仍有效且执行环境属于登记用户。"""
        authorized_uid = resolve_authorized_check_uid(context.job_id, context.worker_id, script_digest)
        if authorized_uid is None or authorized_uid != uid:
            raise StateConflictError("计划检查作业租约已失效")

    return await environment.run_isolated_command(
        uid=uid,
        argv=schedule_check_argv(script=script, cursor=cursor, scheduled_for=scheduled_for),
        timeout=SCRIPT_TIMEOUT_SECONDS,
        output_budget=SCRIPT_OUTPUT_BYTES,
        before_start=require_execution_permission,
    )
