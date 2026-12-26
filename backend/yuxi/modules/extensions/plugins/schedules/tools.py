"""通过当前个人会话管理用户的定时任务。"""

from contextlib import asynccontextmanager
from types import EllipsisType
from typing import Literal

from langchain_core.tools import ToolException, tool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import Field, SerializerFunctionWrapHandler, model_serializer
from sqlalchemy import select

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.extensions.plugins.base import StrictToolInput
from yuxi.modules.schedules.repository import ScheduledAgentRepository
from yuxi.shared.errors import DomainError

_CLEARABLE_SCHEDULE_FIELDS = ("check_script_path", "max_trigger_count", "ends_at")


class ScheduleTarget(StrictToolInput):
    """按稳定 ID 操作一个已有任务。"""

    job_id: str = Field(min_length=1, max_length=64, description="任务 ID，使用任务列表或创建结果中的 job_id")


class TaskQuery(StrictToolInput):
    """分页查询任务摘要，指定 ID 时读取任务指令。"""

    job_id: str | None = Field(None, min_length=1, max_length=64)
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0)


@tool(args_schema=TaskQuery)
async def list_scheduled_tasks(runtime: ToolRuntime, job_id: str | None = None, limit: int = 20, offset: int = 0) -> dict:
    """列出当前项目和智能体的计划任务，指定 job_id 时返回完整指令。

    列表包含暂停、结束和从未运行的任务。trigger_count 是累计登记次数，max_trigger_count 是次数上限。
    配置脚本时，next_run_at_local 是下次检查时间。
    """
    async with _schedule_caller(runtime) as (db, user, session, _, _):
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


class ScheduleChanges(StrictToolInput):
    """创建、修改或恢复计划任务的参数。"""

    job_id: str | None = Field(None, min_length=1, max_length=64, description="已有任务的 ID")
    name: str | None = Field(None, max_length=255, description="任务名称")
    prompt: str | None = Field(None, max_length=32_000, description="触发后交给智能体的完整指令")

    cron_expression: str | None = Field(None, max_length=100, description="周期计划的五段 cron")
    at: str | None = Field(None, max_length=64, description="单次计划的将来时间")
    timezone: str | None = Field(None, max_length=64, description="IANA 时区，如 Asia/Shanghai")
    target: Literal["new", "new_once", "this_session"] | None = Field(
        None,
        description="new 每次新建。new_once 复用专属会话。this_session 沿用当前会话。",
    )

    ends_at: str | None = Field(None, max_length=64, description="自动触发的截止时间")
    check_script_path: str | None = Field(None, max_length=1024, description="个人空间内的 .sh 相对路径")
    max_trigger_count: int | None = Field(None, ge=1, le=2**31 - 1, strict=True, description="累计登记的执行次数上限")
    resume: bool = Field(False, description="传 true 恢复暂停的任务")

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
    """为当前项目和智能体创建、修改或恢复计划任务，返回任务 ID 和摘要。

    创建时填写 name、prompt 和排期，省略 job_id。助理主会话默认沿用 this_session，其他会话默认 new。max_trigger_count 默认不限。
    更新时填写 job_id，只传要改的字段。普通编辑保留启停状态，恢复任务时传 resume=true。

    单次排期填 at，周期排期填 cron_expression 和 timezone。at 与 cron_expression 互斥。
    at 和 ends_at 使用带 UTC 偏移的 ISO 8601，如 2027-01-10T09:30:00+08:00。
    单次计划省略 timezone 时，沿用已有 IANA 时区或使用 at 的偏移。

    ends_at、check_script_path、max_trigger_count 在编辑时省略保留原值，传 null 清空。
    配置脚本后，条件命中才触发，摘要的下次计划时间表示下次检查。
    登记执行时计一次，执行结果不影响计数。
    脚本空输出和检查失败不计。
    """
    from yuxi.modules.schedules.service import build_stable_id, create_scheduled_job, update_scheduled_job

    fields = {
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
    data = {}
    for field, value in fields.items():
        if value is ... or (value is None and field not in _CLEARABLE_SCHEDULE_FIELDS):
            continue
        data[field] = value

    async with _schedule_caller(runtime, write=True) as (db, user, session, turn_id, backend):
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
            if target is None and backend is not None:
                default_target = await backend.schedule_tool_default_target(db=db, session=session)
                if default_target is not None:
                    data["target"] = default_target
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
    from yuxi.modules.schedules.service import update_scheduled_job

    async with _schedule_caller(runtime, write=True) as (db, user, session, _, _):
        job = await update_scheduled_job(db=db, user=user, job_id=job_id, data={"enabled": False}, agent_session=session)
        if job is None:
            raise ToolException("当前项目和智能体下找不到该定时任务")
        return {"job_id": job["id"], "enabled": job["enabled"], "status": job["status"]}


@tool(args_schema=ScheduleTarget)
async def delete_scheduled_task(job_id: str, runtime: ToolRuntime) -> dict:
    """软删除指定任务，停止后续定时触发，保留已经产生的会话与执行记录。"""
    from yuxi.modules.schedules.service import delete_scheduled_job

    async with _schedule_caller(runtime, write=True) as (db, user, session, _, _):
        if not await delete_scheduled_job(db=db, user=user, job_id=job_id, agent_session=session):
            raise ToolException("当前项目和智能体下找不到该定时任务")
        return {"job_id": job_id, "deleted": True}


class RecentRuns(StrictToolInput):
    """限定读取范围和摘要数量。"""

    job_id: str | None = Field(None, min_length=1, max_length=64)
    limit: int = Field(5, ge=1, le=20)
    kind: Literal["all", "check", "execution"] = Field("all", description="记录类型")


@tool(args_schema=RecentRuns)
async def list_recent_scheduled_runs(
    runtime: ToolRuntime, job_id: str | None = None, limit: int = 5, kind: Literal["all", "check", "execution"] = "all"
) -> dict:
    """查看当前项目和智能体的近期计划记录。

    kind=execution 查已登记执行，kind=check 查脚本检查，kind=all 查全部记录。
    """
    async with _schedule_caller(runtime) as (db, user, session, _, _):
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
            backend = await _backend_for_thread(db, context.thread_id)
            repo = ScheduledAgentRepository(db)
            condition = backend.schedule_tool_api_key_session_condition() if backend is not None else None
            caller = await repo.get_tool_caller(**identity, api_key_session_condition=condition)
            if caller is None:
                raise ToolException("定时任务管理需要个人账号的有效运行会话")
            user, session, run = caller
            if write and backend is not None and not await backend.schedule_tool_write_allowed(db=db, run=run):
                raise ToolException("收件通知不能代替本人创建或修改定时任务")
            yield db, user, session, run.turn_id, backend
            if (
                write
                and await repo.get_tool_caller(
                    **identity,
                    lock=True,
                    api_key_session_condition=condition,
                )
                is None
            ):
                raise ToolException("定时任务管理需要个人账号的有效运行会话")
    except DomainError as exc:
        raise ToolException(exc.message) from exc


async def _backend_for_thread(db, thread_id: str):
    """按当前持久会话解析执行后端，缺失或已下线时回到通用策略。"""
    from yuxi.modules.agents.runtime.agent_backends import AgentBackendNotFoundError, get_agent_backend

    agent = await db.scalar(select(Agent).join(Session, Session.agent_id == Agent.slug).where(Session.thread_id == thread_id))
    if agent is None:
        return None
    try:
        return get_agent_backend(agent.backend_id)
    except AgentBackendNotFoundError:
        return None
