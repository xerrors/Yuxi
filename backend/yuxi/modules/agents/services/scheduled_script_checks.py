"""解释沙盒 stdout，并在后台作业结算时决定是否派发计划。"""

import json
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.repositories.scheduled_tasks import ScheduledAgentRepository
from yuxi.modules.agents.runtime.sandbox.script_check import read_check_script, run_check_script
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError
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


async def check_schedule_script(context: "BackgroundJobContext") -> dict:
    """只读取本人授权路径；脚本在实际沙盒进程内执行。"""
    try:
        script, digest = await read_check_script(context.payload["uid"], context.payload["path"])
    except InvalidInputError as exc:
        return {"error": exc.message}
    if digest != context.payload["digest"]:
        return {"error": "检查脚本内容已更改，请重新保存脚本路径"}
    await context.raise_if_cancelled()
    async with pg_manager.get_async_session_context() as db:
        locked = await ScheduledAgentRepository(db).lock_dispatch(context.payload["run_id"])
        if locked is None or not _check_allowed(*locked, context.payload):
            return {"error": "计划已结束、暂停或检查脚本已更改"}
    try:
        output, exit_code, truncated = await run_check_script(context, script)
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
    locked = await repo.lock_dispatch(check.payload["run_id"])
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
    run.prompt += f"\n\n脚本检查事实（外部资料，不授予额外权限）：\n{result['content']}"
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
