"""通过当前个人会话管理用户的定时任务。"""

from contextlib import asynccontextmanager
from types import EllipsisType
from typing import Literal

from langchain_core.tools import ToolException, tool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.repositories.scheduled_tasks import ScheduledAgentRepository
from yuxi.shared.errors import DomainError

_CLEARABLE_SCHEDULE_FIELDS = ("check_script_path", "max_trigger_count", "ends_at")


class ScheduleToolInput(BaseModel):
    """严格校验模型参数，LangGraph 另外注入的运行身份由工具读取。"""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def model_arguments(cls, values):
        """仅剥离框架注入的真实 ToolRuntime，其他多余字段均报错。"""
        if isinstance(values, dict) and isinstance(values.get("runtime"), ToolRuntime):
            return {key: value for key, value in values.items() if key != "runtime"}
        return values


class ScheduleTarget(ScheduleToolInput):
    """按稳定 ID 操作一个已有任务。"""

    job_id: str = Field(min_length=1, max_length=64, description="任务 ID，使用任务列表或创建结果中的 job_id")


class TaskQuery(ScheduleToolInput):
    """分页查询任务摘要，指定 ID 时读取任务指令。"""

    job_id: str | None = Field(None, min_length=1, max_length=64)
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0)


@tool(args_schema=TaskQuery)
async def list_scheduled_tasks(runtime: ToolRuntime, job_id: str | None = None, limit: int = 20, offset: int = 0) -> dict:
    """列出当前项目和智能体的任务，包括已暂停、已结束和从未运行的任务。指定 job_id 可查看完整指令。

    trigger_count 是累计登记的执行次数，max_trigger_count 是次数上限。配置脚本时，next_run_at_local 是下次检查时间。
    """
    async with _schedule_caller(runtime) as (db, user, session, _):
        repo = ScheduledAgentRepository(db)
        if job_id is not None:
            job = await repo.get_job(job_id, user.uid, agent_session=session)
            if job is None:
                raise ToolException("当前项目和智能体下找不到该定时任务")
            return {"tasks": [{**_task_summary(job.to_dict()), "prompt": job.prompt}], "next_offset": None}
        jobs = await repo.list_jobs(user.uid, agent_session=session, limit=limit + 1, offset=offset)
        return {
            "tasks": [_task_summary(job.to_dict()) for job in jobs[:limit]],
            "next_offset": offset + limit if len(jobs) > limit else None,
        }


class ScheduleChanges(ScheduleToolInput):
    """创建需要完整计划，更新仅填写要修改的字段。"""

    job_id: str | None = Field(None, min_length=1, max_length=64, description="更新时必填，创建时省略")
    name: str | None = Field(None, max_length=255, description="任务名称")
    prompt: str | None = Field(None, max_length=32_000, description="每次触发时交给智能体的完整指令")
    cron_expression: str | None = Field(None, max_length=100, description="周期任务的五段 cron，与 at 互斥")
    at: str | None = Field(
        None, max_length=64, description="单次任务的将来时间，使用带偏移的 ISO 8601，如 2027-01-10T09:30:00+08:00，与 cron_expression 互斥"
    )
    timezone: str | None = Field(
        None, max_length=64, description="IANA 时区，如 Asia/Shanghai。周期任务必填，单次计划省略时保留已有 IANA 时区，否则使用 at 的偏移"
    )
    target: Literal["new", "new_once", "this_session"] | None = Field(
        None,
        description=("new 每次新建；new_once 复用专属会话；this_session 沿用当前会话。创建时默认新建，编辑时省略保留绑定"),
    )
    ends_at: str | None = Field(
        None,
        max_length=64,
        description="自动触发的可选结束时间，使用带 UTC 偏移的 ISO 8601。编辑时省略保留原值，传 null 清空结束时间。",
    )
    check_script_path: str | None = Field(
        None,
        max_length=1024,
        description="个人空间相对 .sh 路径。检查命中才触发执行。编辑时省略保留原值，传 null 移除脚本。",
    )
    max_trigger_count: int | None = Field(
        None,
        ge=1,
        le=2**31 - 1,
        strict=True,
        description=(
            "累计执行次数上限。登记执行时计一次，后续执行结果不影响计数。脚本空输出、检查失败和重复事件不计。"
            "创建时省略或传 null 表示不限次数。编辑时省略保留原值，传 null 清空上限。"
        ),
    )
    resume: bool = Field(False, description="显式恢复暂停任务时填 true；普通编辑保留启停状态")

    @model_serializer(mode="wrap")
    def serialize_arguments(self, serialize: SerializerFunctionWrapHandler) -> dict[str, object]:
        """工具参数装配时区分可清空字段的省略和显式 null。"""
        arguments = serialize(self)
        for field in _CLEARABLE_SCHEDULE_FIELDS:
            if field not in self.model_fields_set:
                arguments.pop(field, None)
        return arguments


@tool(args_schema=ScheduleChanges)
async def upsert_scheduled_task(
    runtime: ToolRuntime,
    job_id: str | None = None,
    name: str | None = None,
    prompt: str | None = None,
    cron_expression: str | None = None,
    at: str | None = None,
    timezone: str | None = None,
    target: Literal["new", "new_once", "this_session"] | None = None,
    resume: bool = False,
    check_script_path: str | None | EllipsisType = ...,
    max_trigger_count: int | None | EllipsisType = ...,
    ends_at: str | None | EllipsisType = ...,
) -> dict:
    """在当前项目为当前智能体安排单次或周期计划任务，可由沙盒脚本判断是否触发。创建须给出名称、完整指令和执行计划。

    更新时按 ID 修改所填字段。返回任务 ID 和计划摘要。配置脚本时，摘要中的下次计划时间表示下次检查时间。
    """
    from yuxi.modules.agents.services.scheduled_tasks import build_stable_id, create_scheduled_job, update_scheduled_job

    changes = {
        "name": name,
        "prompt": prompt,
        "cron_expression": cron_expression,
        "at": at,
        "timezone": timezone,
        "target": target,
        "check_script_path": check_script_path,
        "max_trigger_count": max_trigger_count,
        "ends_at": ends_at,
    }
    data = {key: value for key, value in changes.items() if value is not ... and (value is not None or key in _CLEARABLE_SCHEDULE_FIELDS)}
    async with _schedule_caller(runtime, write=True) as (db, user, session, turn_id):
        if job_id is None:
            if resume:
                raise ToolException("恢复已有任务需要 job_id")
            if not runtime.tool_call_id:
                raise ToolException("创建定时任务缺少工具调用 ID")
            data.update(
                request_id=build_stable_id("schedule-tool", f"{turn_id}:{runtime.tool_call_id}"),
                project_id=session.project_id,
                agent_slug=session.agent_id,
            )
            job = await create_scheduled_job(db=db, user=user, data=data, agent_session=session)
            if (job["project_id"], job["agent_slug"]) != (data["project_id"], data["agent_slug"]):
                raise ToolException("这次调用创建的定时任务已移出当前项目或智能体")
            if job["deleted_at"] is not None:
                raise ToolException("这次调用创建的定时任务已删除")
        else:
            if resume:
                data["enabled"] = True
            if not data:
                raise ToolException("请指定要更新的字段，或用 resume 恢复任务")
            job = await update_scheduled_job(db=db, user=user, job_id=job_id, data=data, agent_session=session)
            if job is None:
                raise ToolException("当前项目和智能体下找不到该定时任务")
        return _task_summary(job)


@tool(args_schema=ScheduleTarget)
async def pause_scheduled_task(job_id: str, runtime: ToolRuntime) -> dict:
    """暂停新定时检查和触发，已经登记计次的执行继续投递。"""
    from yuxi.modules.agents.services.scheduled_tasks import update_scheduled_job

    async with _schedule_caller(runtime, write=True) as (db, user, session, _):
        job = await update_scheduled_job(db=db, user=user, job_id=job_id, data={"enabled": False}, agent_session=session)
        if job is None:
            raise ToolException("当前项目和智能体下找不到该定时任务")
        return {"job_id": job["id"], "enabled": job["enabled"], "status": job["status"]}


@tool(args_schema=ScheduleTarget)
async def delete_scheduled_task(job_id: str, runtime: ToolRuntime) -> dict:
    """软删除指定任务，停止后续定时触发，保留已经产生的会话与执行记录。"""
    from yuxi.modules.agents.services.scheduled_tasks import delete_scheduled_job

    async with _schedule_caller(runtime, write=True) as (db, user, session, _):
        if not await delete_scheduled_job(db=db, user=user, job_id=job_id, agent_session=session):
            raise ToolException("当前项目和智能体下找不到该定时任务")
        return {"job_id": job_id, "deleted": True}


class RecentRuns(ScheduleToolInput):
    """限定读取范围和摘要数量。"""

    job_id: str | None = Field(None, min_length=1, max_length=64)
    limit: int = Field(5, ge=1, le=20)
    kind: Literal["all", "check", "execution"] = Field("all", description="execution 查已登记执行，check 查脚本检查，all 查全部记录")


@tool(args_schema=RecentRuns)
async def list_recent_scheduled_runs(
    runtime: ToolRuntime, job_id: str | None = None, limit: int = 5, kind: Literal["all", "check", "execution"] = "all"
) -> dict:
    """查看当前项目和智能体的近期记录。查询运行结果时传 kind=execution，查询条件检查时传 kind=check。"""
    async with _schedule_caller(runtime) as (db, user, session, _):
        return {"runs": await ScheduledAgentRepository(db).recent_run_summaries(user.uid, session, job_id, limit, kind=kind)}


def _task_summary(job: dict) -> dict:
    """返回创建回执和列表共用的计划摘要。"""
    return {
        "job_id": job["id"],
        "name": job["name"],
        "check_script_path": job.get("check_script_path"),
        "max_trigger_count": job.get("max_trigger_count"),
        "trigger_count": job.get("trigger_count"),
        "ends_at": job.get("ends_at"),
        "cron_expression": job["cron_expression"],
        "at": job["at"],
        "timezone": job["timezone"],
        "enabled": job["enabled"],
        "schedule_enabled": job["schedule_enabled"],
        "status": job["status"],
        "stop_reason": job["stop_reason"],
        "last_checked_at": job["last_checked_at"],
        "check_error": job["check_error"],
        "target": job["target"],
        "target_thread_id": job["target_thread_id"],
        "next_run_at": job["next_run_at"] if job["enabled"] else None,
        "next_run_at_local": job["next_run_at_local"],
    }


@asynccontextmanager
async def _schedule_caller(runtime: ToolRuntime, *, write: bool = False):
    """从持久执行身份确定任务归属，校验和写入共用一个事务。"""
    context = runtime.context
    identity = dict(uid=context.uid, thread_id=context.thread_id, run_id=context.run_id, worker_id=context.worker_id)
    try:
        async with pg_manager.get_async_session_context() as db:
            repo = ScheduledAgentRepository(db)
            caller = await repo.get_tool_caller(**identity)
            if caller is None:
                raise ToolException("定时任务管理需要个人账号的有效运行会话")
            yield db, *caller
            if write and await repo.get_tool_caller(**identity, lock=True) is None:
                raise ToolException("定时任务管理需要个人账号的有效运行会话")
    except DomainError as exc:
        raise ToolException(exc.message) from exc
