"""沙盒服务唯一的内部 HTTP 入口与对话命令消费者。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import HTTPConnection

from yuxi.infrastructure.http_disconnect import until_disconnected
from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.modules.sandbox.container.engine import EngineError
from yuxi.modules.sandbox.container.provider import ContainerSandboxProvider
from yuxi.modules.sandbox.container.settings import ContainerSettings
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.managed_process import Operation
from yuxi.modules.sandbox.provider import SandboxError, SandboxProvider
from yuxi.modules.sandbox.repositories.executions import ExecutionRepository
from yuxi.modules.schedules.check_transport import (
    SCHEDULE_CHECK_ROUTE,
    SCRIPT_MAX_BYTES,
)
from yuxi.modules.schedules.script_check_authorization import resolve_runner_authorized_check_uid
from yuxi.sandbox_runner import operations
from yuxi.sandbox_runner.browser import router as browser_router
from yuxi.sandbox_runner.browser_viewer import router as browser_viewer_router
from yuxi.sandbox_runner.commands import SandboxCommandRunner, sandbox_consumer
from yuxi.sandbox_runner.settings import runner_backend, runner_token
from yuxi.shared.errors import StateConflictError, UpstreamError

logger = logging.getLogger("yuxi.sandbox_runner")


class UserRequest(BaseModel):
    """已由业务侧授权的用户身份。"""

    model_config = ConfigDict(extra="forbid")
    uid: str = Field(min_length=1, max_length=128)


class RebuildRequest(UserRequest):
    """只重建用户确认过的环境。"""

    rebuild_token: str = Field(pattern=r"^[0-9a-f]{64}$")


class WorkspaceOwnersRequest(BaseModel):
    """仅返回本轮工作区核算范围内的挂载归属。"""

    model_config = ConfigDict(extra="forbid")
    uids: list[str]


class SkillFetchRequest(UserRequest):
    """可信应用发起的固定 Skills CLI 参数，不接收用户环境和命令文本。"""

    operation: operations.SkillOperation


class EnvironmentVerificationRequest(UserRequest):
    """可信应用提交已保存变量的摘要，探针命令由 runner 固定。"""

    digests: dict[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")], Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = (
        Field(max_length=200)
    )


class ScheduleCheckRequest(BaseModel):
    """传递已登记的脚本和持有检查租约的 worker。"""

    model_config = ConfigDict(extra="forbid")
    worker_id: str = Field(alias="owner", min_length=1, max_length=256)
    script: str
    scheduled_for: str = Field(min_length=1, max_length=80)


def probe_backend_readiness(provider: SandboxProvider) -> None:
    """核对执行后端及内部入口需要的权限。"""
    provider.health()
    if resolve_runner_authorized_check_uid(None, None, None) is not None:
        raise RuntimeError("计划检查授权函数返回了无效探测结果")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """按部署装配命令消费者、环境维护和内部请求。"""
    provider: SandboxProvider
    app.state.token = runner_token()
    backend = runner_backend()
    if backend == "cube":
        from yuxi.modules.abridge.integrations.sandbox.activity import browser_pause_checks

        cube = CubeSandboxProvider(pause_checks=browser_pause_checks())
        provider = cube
        repository = ExecutionRepository(on_released=cube.record_command_release)
    else:
        provider = ContainerSandboxProvider(ContainerSettings.from_env())
        repository = ExecutionRepository()
    readiness_probe = partial(probe_backend_readiness, provider)
    await asyncio.to_thread(readiness_probe)
    max_jobs = get_int_env("SANDBOX_COMMAND_MAX_JOBS", 16)
    runner = SandboxCommandRunner(provider, repository, max_jobs=max_jobs)
    app.state.provider = provider

    async with sandbox_consumer(runner, readiness_probe=readiness_probe) as is_ready:
        app.state.is_ready = is_ready
        app.state.runner = runner
        maintenance = asyncio.create_task(_maintain_environments(provider.maintain_environments, provider.maintenance_interval_seconds))
        try:
            yield
        finally:
            maintenance.cancel()
            await asyncio.gather(maintenance, return_exceptions=True)


async def _maintain_environments(operation: Callable[[], None], interval: int) -> None:
    """独立巡检当前后端的环境，失败后按原周期重试。"""
    while True:
        try:
            await asyncio.to_thread(operation)
        except Exception:
            logger.exception("Sandbox environment maintenance failed: operation=%s", operation.__name__)
        await asyncio.sleep(interval)


async def authenticate(request: HTTPConnection, authorization: str | None = Header(default=None)) -> None:
    """所有部署使用同一认证边界，仅 Runner 持有运行时权限。"""
    if not authorization or not secrets.compare_digest(authorization.encode(), f"Bearer {request.app.state.token}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


app = FastAPI(
    title="Yuxi sandbox runner",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
    dependencies=[Depends(authenticate)],
)
app.include_router(browser_router)
app.include_router(browser_viewer_router)


@app.get("/v1/ready")
async def ready(request: Request) -> dict:
    """认证成功并且当前进程近期已核实命令轮询、执行授权与后端可用。"""
    if not request.app.state.is_ready():
        raise HTTPException(status_code=503, detail="sandbox_unavailable")
    return {"ok": True}


@app.get("/v1/environment")
def status(request: Request, uid: str) -> dict:
    """只读检查实际运行状态，不触发唤醒。"""
    return request.app.state.provider.status(uid)


@app.post("/v1/environment/start")
def start_environment(request: Request, body: UserRequest) -> dict:
    """复用命令执行的准备逻辑，保留已存在的用户环境。"""
    provider = request.app.state.provider
    if not isinstance(provider, CubeSandboxProvider):
        raise StateConflictError("容器沙盒按会话创建，不支持单独启动", code="sandbox_ephemeral")
    provider.start_environment(body.uid)
    return provider.status(body.uid)


@app.post("/v1/environment/rebuild")
def rebuild(request: Request, body: RebuildRequest) -> dict:
    """重建持久环境，执行时再核对代次及占用。"""
    provider = request.app.state.provider
    if not isinstance(provider, CubeSandboxProvider):
        raise StateConflictError("容器沙盒按会话创建，不支持重建", code="sandbox_ephemeral")
    return provider.rebuild(body.uid, rebuild_token=body.rebuild_token)


async def _run_operation(request: Request, operation: Operation) -> dict:
    """同步操作统一跟随请求取消，执行器确认清理后才释放占用。"""
    return await until_disconnected(request, request.app.state.runner.run(operation))


@app.post("/v1/environment/disk-usage")
async def disk_usage(request: Request, body: UserRequest) -> dict:
    """显式查询持久主目录时允许唤醒。"""
    provider = request.app.state.provider
    if not isinstance(provider, CubeSandboxProvider):
        raise UpstreamError("容器沙盒没有持久主目录，磁盘用量由宿主工作区管理")
    if not await asyncio.to_thread(provider.repository.registered_sandbox, body.uid):
        raise StateConflictError("运行环境尚未创建", code="sandbox_unavailable")
    result = await _run_operation(request, operations.disk_usage(body.uid))
    return operations.disk_result(result)


@app.post("/v1/skill-fetches/{request_id}")
async def fetch_skills(request: Request, request_id: str, body: SkillFetchRequest) -> dict:
    """只接受固定 Skills CLI 请求。"""
    operation = operations.fetch_skills(body.uid, request_id, body.operation)
    return await _run_operation(request, operation)


@app.post(SCHEDULE_CHECK_ROUTE)
async def run_schedule_check(request: Request, job_id: str, body: ScheduleCheckRequest) -> dict:
    """校验内部请求并交给一次性命令入口。"""
    script_bytes = body.script.encode()
    if (
        re.fullmatch(r"[0-9a-f]{32}", job_id) is None
        or not body.worker_id.strip()
        or "\0" in body.worker_id
        or "\0" in body.script
        or len(script_bytes) > SCRIPT_MAX_BYTES
        or "\0" in body.scheduled_for
    ):
        raise HTTPException(status_code=400, detail="计划检查参数非法")
    digest = hashlib.sha256(script_bytes).hexdigest()

    def authorize() -> str:
        """启动前复核当前计划许可。"""
        uid = resolve_runner_authorized_check_uid(job_id, body.worker_id, digest)
        if uid is None:
            raise HTTPException(status_code=409, detail="计划检查作业租约已失效")
        return uid

    uid = await asyncio.to_thread(authorize)
    operation = operations.schedule_check(uid, job_id, body.script, body.scheduled_for, authorize)
    return await _run_operation(request, operation)


@app.post("/v1/environment-verifications")
async def verify_environment(request: Request, body: EnvironmentVerificationRequest) -> dict[str, bool]:
    """只返回已保存环境变量的匹配结果。"""
    operation = await asyncio.to_thread(operations.verify_env, body.uid, body.digests)
    result = await _run_operation(request, operation)
    return operations.verification_result(result, body.digests)


@app.post("/v1/workspace-mount-owners")
def workspace_mount_owners(request: Request, body: WorkspaceOwnersRequest) -> dict:
    """核对仍可能写入 Workspace 的用户。"""
    return {"uids": sorted(request.app.state.provider.active_workspace_uids(body.uids))}


@app.get("/v1/stats")
def stats(request: Request) -> dict[str, int | str]:
    """统计当前部署管理的实例。"""
    return request.app.state.provider.vm_stats()


@app.exception_handler(StateConflictError)
@app.exception_handler(UpstreamError)
def domain_error_handler(_, exc: StateConflictError | UpstreamError) -> JSONResponse:
    """保留可处理的业务冲突和错误码。"""
    return JSONResponse(status_code=409 if isinstance(exc, StateConflictError) else 503, content={"detail": exc.message, "code": exc.code})


@app.exception_handler(SandboxError)
def sandbox_error_handler(_, exc: SandboxError) -> JSONResponse:
    """把 runner 的受控错误映射为稳定 HTTP 状态。"""
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.exception_handler(EngineError)
def engine_error_handler(_, exc: EngineError) -> JSONResponse:
    """Docker/Podman 故障对外只暴露不可用，不泄露宿主路径。"""
    logger.error("Sandbox engine request failed: status=%s", exc.status_code)
    return JSONResponse(status_code=503, content={"detail": "容器运行时不可用"})
