"""执行计划脚本检查，并按结果登记是否触发。"""

import asyncio
import hashlib
from typing import TYPE_CHECKING

from yuxi.infrastructure.observability.logging import logger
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

if TYPE_CHECKING:
    from yuxi.workers.background_job_context import BackgroundJobContext


async def run_script_check_job(context: "BackgroundJobContext") -> dict:
    """只读取本人授权路径；脚本在实际沙盒进程内执行。"""
    try:
        script, digest = await read_check_script(context.payload["uid"], context.payload["path"])
    except InvalidInputError as exc:
        return {"error": exc.message}
    if digest != context.payload["digest"]:
        return {"error": "检查脚本内容已更改，请重新保存脚本路径"}
    try:
        output, exit_code, truncated = await execute_script_check(context, script, digest=digest)
    except Exception as exc:
        logger.warning("计划脚本检查的沙盒执行失败: check_job={}, error_type={}", context.job_id, type(exc).__name__)
        return {"error": "沙盒执行失败，请检查运行环境"}
    if exit_code != 0:
        return {"error": f"检查脚本退出码 {exit_code}"}
    if truncated:
        return {"error": "检查脚本输出超出大小限制"}
    return parse_check_output(output)


def parse_check_output(output: str) -> dict[str, str]:
    """空白表示未命中，保留可存储的普通正文。"""
    content = output.strip().replace("\0", "\ufffd")
    # 已上线的旧脚本应明确失败，避免把旧格式误作触发正文。
    if content.partition("\n")[0].removesuffix("\r") == "YUXI_CHECK_RESULT_V1":
        return {"error": "检查脚本使用了旧输出协议，请改为输出纯文本"}
    if len(content) > 16_000:
        return {"error": "检查脚本正文超出大小限制"}
    return {"content": content}


async def finish_schedule_script(db, check, *, result: dict) -> None:
    """持有计划行锁复核资格，并在正文命中时登记触发。"""
    payload = check.payload
    locked = await ScheduledAgentRepository(db).lock_occurrence(payload["run_id"])
    if locked is None:
        return
    user, job, run = locked
    if run.status == "check_cancelling":
        run.status = "check_cancelled"
        return
    if run.status != "checking":
        return
    now = utc_now()
    if (
        user.is_deleted
        or str(user.uid) != payload["uid"]
        or (job.check_script_path, job.check_script_digest) != (payload["path"], payload["digest"])
        or not job.can_trigger(now, manual=run.trigger == "manual")
    ):
        run.status = "check_cancelled"
        run.error_message = "计划已结束、暂停或检查脚本已更改"
        return
    job.last_checked_at = now
    job.check_error = result.get("error")
    if job.check_error:
        run.status = "check_failed"
        run.error_message = job.check_error
        return
    content = result.get("content")
    if not content:
        run.status = "check_skipped"
        run.error_message = "条件未命中"
        return
    job.register_trigger(run)
    run.script_output = content
    # 已提交的触发由现有恢复扫描领取，无需等待派发中断的宽限时间。
    run.retry_after = now


async def fail_schedule_script(db, check, error: str) -> None:
    """后台作业失联、取消或超时后收敛检查记录。"""
    await finish_schedule_script(db, check, result={"error": "脚本检查未完成，请查看运行环境"})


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


async def execute_script_check(context: "BackgroundJobContext", script: str, *, digest: str) -> tuple[str, int, bool]:
    """按部署选择计划检查入口，由实际执行方复核租约。"""
    environment = get_sandbox_provider()
    scheduled_for = context.payload["scheduled_for"]
    if environment.backend == "container":
        return await request_schedule_check(
            environment.client,
            check_job_id=context.job_id,
            worker_id=context.worker_id,
            script=script,
            scheduled_for=scheduled_for,
        )

    uid = context.payload["uid"]

    def require_execution_permission() -> None:
        """核对作业租约仍有效且执行环境属于登记用户。"""
        if resolve_authorized_check_uid(context.job_id, context.worker_id, digest) != uid:
            raise StateConflictError("计划检查作业租约已失效")

    return await environment.run_isolated_command(
        uid=uid,
        argv=schedule_check_argv(script=script, scheduled_for=scheduled_for),
        timeout=SCRIPT_TIMEOUT_SECONDS,
        output_budget=SCRIPT_OUTPUT_BYTES,
        before_start=require_execution_permission,
    )
