"""沙盒命令消费者与 Container 内部 HTTP 入口。"""

from __future__ import annotations

import asyncio
import logging
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.infrastructure.worker_health import require_sandbox_consumer
from yuxi.modules.agents.repositories.session_commands import RunnerCommandRepository
from yuxi.modules.agents.runtime.sandbox.provider import validate_sandbox_configuration
from yuxi.modules.agents.services.transport import get_sandbox_queue_signing_key, publish_sandbox_event
from yuxi.sandbox_runner.consumer import sandbox_consumer
from yuxi.sandbox_runner.engine import EngineError
from yuxi.sandbox_runner.manager import (
    ContainerManager,
    SandboxError,
)
from yuxi.sandbox_runner.settings import RunnerSettings

logger = logging.getLogger("yuxi.sandbox_runner")


class SkillFetchRequest(BaseModel):
    """可信应用发起的固定 Skills CLI 参数，不接收用户环境和命令文本。"""

    uid: str
    args: list[str] = Field(..., min_length=5, max_length=205)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """按部署只装配一个后端，Cube 跳过 Docker 和容器清理任务。"""
    from yuxi.sandbox_runner.commands import SandboxCommandRunner

    get_sandbox_queue_signing_key()
    backend = validate_sandbox_configuration()
    if backend == "cube":
        from yuxi.modules.agents.runtime.sandbox.cube_provider import CubeSandboxProvider

        provider = CubeSandboxProvider()
    else:
        provider = ContainerManager(RunnerSettings.from_env())
    await asyncio.to_thread(provider.health)
    max_jobs = get_int_env("SANDBOX_COMMAND_MAX_JOBS", 16)
    runner = SandboxCommandRunner(provider, RunnerCommandRepository(), max_jobs=max_jobs, notify=publish_sandbox_event)
    app.state.provider = provider

    async with sandbox_consumer(runner, max_jobs):
        if not isinstance(provider, ContainerManager):
            yield
            return

        settings = provider.settings
        skill_workers = max(8, min(256, settings.max_containers * settings.max_execs))
        app.state.skill_executor = ThreadPoolExecutor(max_workers=skill_workers, thread_name_prefix="sandbox-skill")
        sweep = asyncio.create_task(_container_sweep_loop(provider))
        try:
            yield
        finally:
            sweep.cancel()
            await asyncio.gather(sweep, return_exceptions=True)
            app.state.skill_executor.shutdown(wait=False, cancel_futures=True)


async def _container_sweep_loop(manager: ContainerManager) -> None:
    """按空闲配置周期清理本部署中可以回收的容器。"""
    while True:
        try:
            removed = await asyncio.to_thread(manager.sweep_containers)
            if removed:
                logger.info("Removed idle or retired sandbox containers: count=%s", removed)
        except Exception:
            logger.exception("Sandbox container sweep failed")
        await asyncio.sleep(min(30, manager.settings.idle_seconds))


app = FastAPI(
    title="Yuxi sandbox runner",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


def authenticated_container(authorization: str | None = Header(default=None)) -> ContainerManager:
    """只在 Container 部署对持有内部令牌的请求提供 Docker 能力。"""
    provider = app.state.provider
    if not isinstance(provider, ContainerManager):
        raise HTTPException(status_code=404)
    expected = f"Bearer {provider.settings.token}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="unauthorized")
    return provider


Container = Annotated[ContainerManager, Depends(authenticated_container)]
router = APIRouter()


@app.get("/healthz")
def health() -> JSONResponse:
    """健康检查同时证明 Docker、镜像和挂载根可用。"""
    try:
        return JSONResponse(app.state.provider.health())
    except Exception:
        logger.exception("Sandbox runner health check failed")
        return JSONResponse(status_code=503, content={"ok": False, "error": "sandbox_unavailable"})


@app.get("/ready")
async def ready() -> dict:
    """命令队列正常轮询且所选后端可用时允许接流量。"""
    try:
        await require_sandbox_consumer()
        await asyncio.to_thread(app.state.provider.health)
    except Exception:
        raise HTTPException(status_code=503, detail="sandbox_unavailable") from None
    return {"ok": True}


@router.get("/v1/health")
def authenticated_health(manager: Container) -> dict:
    """认证后的就绪检查，证明 API/worker 与 runner 共享同一 token。"""
    return manager.health()


@router.post("/v1/skill-fetches/{request_id}")
async def fetch_skills(request_id: str, body: SkillFetchRequest, manager: Container) -> dict:
    """在独立一次性容器获取包，结束后确认容器清理再返回。"""
    operation = partial(manager.fetch_skills, uid=body.uid, request_id=request_id, args=body.args)
    return await asyncio.get_running_loop().run_in_executor(app.state.skill_executor, operation)


@router.get("/v1/containers")
def list_containers(manager: Container) -> dict:
    """读取受管容器及实际占用。"""
    return manager.list_containers()


@router.get("/v1/stats")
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


app.include_router(router)
