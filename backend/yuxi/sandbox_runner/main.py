"""沙盒命令消费者与 Container 内部 HTTP 入口。"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.infrastructure.worker_health import require_sandbox_consumer
from yuxi.modules.agents.repositories.session_commands import RunnerCommandRepository
from yuxi.modules.sandbox.container.engine import EngineError
from yuxi.modules.sandbox.container.provider import (
    ContainerSandboxProvider,
    SandboxError,
)
from yuxi.modules.sandbox.container.settings import ContainerSettings
from yuxi.modules.sandbox.environment import validate_sandbox_configuration
from yuxi.modules.sandbox.provider import SandboxProvider
from yuxi.sandbox_runner.commands import SandboxCommandRunner, sandbox_consumer

logger = logging.getLogger("yuxi.sandbox_runner")


class SkillFetchRequest(BaseModel):
    """可信应用发起的固定 Skills CLI 参数，不接收用户环境和命令文本。"""

    uid: str
    args: list[str] = Field(..., min_length=5, max_length=205)


class ScheduleCheckRequest(BaseModel):
    """计划模块提交的检查输入。脚本文本只在 runner 内交给来宾 supervisor。"""

    model_config = ConfigDict(extra="forbid")
    owner: str = Field(min_length=1, max_length=256)
    script: str
    cursor: JsonValue
    scheduled_for: str = Field(min_length=1, max_length=80)


class EnvironmentVerificationRequest(BaseModel):
    """可信应用提交已保存变量的摘要，探针命令由 runner 固定。"""

    model_config = ConfigDict(extra="forbid")
    uid: str
    digests: dict[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")], Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = (
        Field(max_length=200)
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """按部署装配命令消费者和环境维护，只有 Container 提供独立 Skill 获取与环境验证。"""
    provider: SandboxProvider
    backend = validate_sandbox_configuration()
    if backend == "cube":
        from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider

        cube = CubeSandboxProvider()
        provider = cube
        repository = RunnerCommandRepository(on_released=cube.record_command_release)
    else:
        provider = ContainerSandboxProvider(ContainerSettings.from_env())
        repository = RunnerCommandRepository()
    await asyncio.to_thread(provider.health)
    max_jobs = get_int_env("SANDBOX_COMMAND_MAX_JOBS", 16)
    runner = SandboxCommandRunner(provider, repository, max_jobs=max_jobs)
    app.state.provider = provider

    async with sandbox_consumer(runner):
        skill_executor = None
        if isinstance(provider, ContainerSandboxProvider):
            settings = provider.settings
            skill_workers = max(8, min(256, settings.max_containers * settings.max_execs))
            skill_executor = ThreadPoolExecutor(max_workers=skill_workers, thread_name_prefix="sandbox-skill")
            app.state.skill_executor = skill_executor

        maintenance = asyncio.create_task(_maintain_environments(provider.maintain_environments, provider.maintenance_interval_seconds))
        try:
            yield
        finally:
            maintenance.cancel()
            await asyncio.gather(maintenance, return_exceptions=True)
            if skill_executor is not None:
                skill_executor.shutdown(wait=False, cancel_futures=True)


async def _maintain_environments(operation: Callable[[], None], interval: int) -> None:
    """独立巡检当前后端的环境，失败后按原周期重试。"""
    while True:
        try:
            await asyncio.to_thread(operation)
        except Exception:
            logger.exception("Sandbox environment maintenance failed: operation=%s", operation.__name__)
        await asyncio.sleep(interval)


app = FastAPI(
    title="Yuxi sandbox runner",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


def authenticated_container(authorization: str | None = Header(default=None)) -> ContainerSandboxProvider:
    """只在 Container 部署对持有内部令牌的请求提供 Docker 能力。"""
    provider = app.state.provider
    if not isinstance(provider, ContainerSandboxProvider):
        raise HTTPException(status_code=404)
    expected = f"Bearer {provider.settings.token}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="unauthorized")
    return provider


Container = Annotated[ContainerSandboxProvider, Depends(authenticated_container)]


@app.get("/healthz")
def health() -> JSONResponse:
    """核对当前执行后端的可用性。"""
    try:
        return JSONResponse(app.state.provider.health())
    except Exception:
        logger.exception("Sandbox runner health check failed")
        return JSONResponse(status_code=503, content={"ok": False, "error": "sandbox_unavailable"})


@app.get("/ready")
async def ready() -> dict:
    """最近核实命令轮询及后端可用时允许接流量。"""
    try:
        await require_sandbox_consumer()
    except Exception:
        raise HTTPException(status_code=503, detail="sandbox_unavailable") from None
    return {"ok": True}


@app.get("/v1/health")
def authenticated_health(manager: Container) -> dict:
    """核对内部认证及 Container 后端的可用性。"""
    return manager.health()


@app.post("/v1/skill-fetches/{request_id}")
async def fetch_skills(request_id: str, body: SkillFetchRequest, manager: Container) -> dict:
    """在独立一次性容器获取包，结束后确认容器清理再返回。"""
    operation = partial(manager.fetch_skills, uid=body.uid, request_id=request_id, args=body.args)
    return await asyncio.get_running_loop().run_in_executor(app.state.skill_executor, operation)


@app.post("/v1/schedule-checks/{job_id}")
async def check_schedule_script(job_id: str, body: ScheduleCheckRequest, manager: Container) -> dict:
    """在独立一次性容器执行计划检查，等待清理后再返回有界结果。"""
    operation = partial(
        manager.check_schedule_script,
        job_id=job_id,
        owner=body.owner,
        script=body.script,
        cursor=body.cursor,
        scheduled_for=body.scheduled_for,
    )
    return await asyncio.get_running_loop().run_in_executor(app.state.skill_executor, operation)


@app.post("/v1/environment-verifications")
def verify_environment(body: EnvironmentVerificationRequest, manager: Container) -> dict[str, bool]:
    """只返回变量的匹配结果。"""
    try:
        return manager.verify_env(uid=body.uid, digests=body.digests)
    except EngineError as exc:
        # Docker 可能在执行错误中反射环境值，只记录故障类型和状态。
        logger.error("Sandbox environment verification failed: type=%s status=%s", type(exc).__name__, exc.status_code)
        raise HTTPException(status_code=503, detail="容器环境验证不可用") from None


@app.get("/v1/containers")
def list_containers(manager: Container) -> dict:
    """读取受管容器及实际占用。"""
    return manager.list_containers()


@app.get("/v1/workspace-mount-owners")
def workspace_mount_owners(manager: Container) -> dict[str, list[str]]:
    """读取本部署仍持有可写 Workspace 挂载的用户目录名。"""
    return {"owners": manager.workspace_mount_owners()}


@app.get("/v1/stats")
def stats(manager: Container) -> dict:
    """读取运行中与全部受管容器数量。"""
    return manager.stats()


@app.exception_handler(SandboxError)
def sandbox_error_handler(_, exc: SandboxError) -> JSONResponse:
    """把 runner 的受控错误映射为稳定 HTTP 状态。"""
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.exception_handler(EngineError)
def engine_error_handler(_, exc: EngineError) -> JSONResponse:
    """Docker/Podman 故障对外只暴露不可用，不泄露宿主路径。"""
    logger.error("Sandbox engine request failed: %s", exc)
    return JSONResponse(status_code=503, content={"detail": "容器运行时不可用"})
