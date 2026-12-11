"""计划检查的来宾参数及 Container Runner 内部 HTTP 协议。"""

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from functools import partial

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.sandbox.container.client import SandboxRunnerClient
from yuxi.modules.sandbox.container.provider import ContainerSandboxProvider
from yuxi.modules.schedules.script_check_authorization import resolve_runner_authorized_check_uid
from yuxi.shared.errors import UpstreamError

SCRIPT_MAX_BYTES = 32_768
SCRIPT_OUTPUT_BYTES = 24_576
SCRIPT_TIMEOUT_SECONDS = 20
_CHECK_ROUTE = "/v1/schedule-checks/{job_id}"

# 检查只读 stdout，脚本在固定环境中启动。
_SCRIPT_LAUNCHER = """import os, sys
script, cursor, scheduled_for = sys.argv[1:]
os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
os.execve('/bin/bash', ['/bin/bash', '--noprofile', '--norc', '-c', script], {
    'PATH': '/usr/local/bin:/usr/bin:/bin',
    'HOME': '/home/user',
    'LANG': 'C.UTF-8',
    'YUXI_CHECK_CURSOR': cursor,
    'YUXI_CHECK_SCHEDULED_FOR': scheduled_for,
})
"""


class ScheduleCheckRequest(BaseModel):
    """传递已登记的脚本和持有检查租约的 worker。"""

    model_config = ConfigDict(extra="forbid")
    worker_id: str = Field(alias="owner", min_length=1, max_length=256)
    script: str
    cursor: JsonValue
    scheduled_for: str = Field(min_length=1, max_length=80)


async def request_schedule_check(
    client: SandboxRunnerClient,
    *,
    check_job_id: str,
    worker_id: str,
    script: str,
    cursor: JsonValue,
    scheduled_for: str,
) -> tuple[str, int, bool]:
    """向 Runner 提交检查，等待来宾清理和最终回执。"""
    body = {"owner": worker_id, "script": script, "cursor": cursor, "scheduled_for": scheduled_for}
    result = await await_io(
        asyncio.to_thread(client.request_json, "POST", _CHECK_ROUTE.format(job_id=check_job_id), timeout=40, payload=body)
    )
    output, exit_code, truncated = result.get("output"), result.get("exit_code"), result.get("truncated")
    if not isinstance(output, str) or type(exit_code) is not int or type(truncated) is not bool:
        raise UpstreamError("沙盒返回了无效检查结果")
    return output, exit_code, truncated


def schedule_check_router(container: Callable[..., ContainerSandboxProvider]) -> APIRouter:
    """把计划检查挂到 Runner 的认证入口。"""
    router = APIRouter()

    @router.post(_CHECK_ROUTE)
    async def run_schedule_check(
        job_id: str, body: ScheduleCheckRequest, request: Request, manager: ContainerSandboxProvider = Depends(container)
    ) -> dict:
        """根据原脚本和租约签发当次进程的启动许可。"""
        argv = _request_argv(job_id, body)
        digest = hashlib.sha256(body.script.encode()).hexdigest()

        def authorize() -> str:
            """每次启动复核均读取当前计划许可。"""
            uid = resolve_runner_authorized_check_uid(job_id, body.worker_id, digest)
            if uid is None:
                raise HTTPException(status_code=409, detail="计划检查作业租约已失效")
            return uid

        operation = partial(
            manager.run_isolated_command,
            operation_id=job_id,
            argv=argv,
            timeout=SCRIPT_TIMEOUT_SECONDS,
            output_budget=SCRIPT_OUTPUT_BYTES,
            before_start=authorize,
        )
        return await asyncio.get_running_loop().run_in_executor(request.app.state.container_request_executor, operation)

    return router


def require_schedule_check_authorization() -> None:
    """用 Runner 的实际数据库角色确认可执行授权函数。"""
    if resolve_runner_authorized_check_uid(None, None, None) is not None:
        raise RuntimeError("计划检查授权函数返回了无效探测结果")


def schedule_check_argv(*, script: str, cursor: JsonValue, scheduled_for: str) -> list[str]:
    """构造两种沙盒使用的固定命令，保留脚本和输入参数边界。"""
    return ["/usr/bin/python3", "-I", "-c", _SCRIPT_LAUNCHER, script, json.dumps(cursor, allow_nan=False), scheduled_for]


def _request_argv(job_id: str, body: ScheduleCheckRequest) -> list[str]:
    """在 HTTP 边界约束检查身份、脚本和参数的大小。"""
    if (
        re.fullmatch(r"[0-9a-f]{32}", job_id) is None
        or not body.worker_id.strip()
        or "\0" in body.worker_id
        or "\0" in body.script
        or len(body.script.encode()) > SCRIPT_MAX_BYTES
        or "\0" in body.scheduled_for
    ):
        raise HTTPException(status_code=400, detail="计划检查参数非法")
    try:
        return schedule_check_argv(script=body.script, cursor=body.cursor, scheduled_for=body.scheduled_for)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="计划检查参数非法") from None
