"""计划检查的来宾参数及 Container Runner 内部 HTTP 协议。"""

import asyncio

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.sandbox.container.client import SandboxRunnerClient
from yuxi.shared.errors import UpstreamError

SCRIPT_MAX_BYTES = 32_768
SCRIPT_OUTPUT_BYTES = 24_576
SCRIPT_TIMEOUT_SECONDS = 20
SCHEDULE_CHECK_ROUTE = "/v1/schedule-checks/{job_id}"

# 检查只读 stdout，脚本在固定环境中启动。
_SCRIPT_LAUNCHER = """import os, sys
script, scheduled_for = sys.argv[1:]
os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
os.execve('/bin/bash', ['/bin/bash', '--noprofile', '--norc', '-c', script], {
    'PATH': '/usr/local/bin:/usr/bin:/bin',
    'HOME': '/home/user',
    'LANG': 'C.UTF-8',
    'YUXI_CHECK_SCHEDULED_FOR': scheduled_for,
})
"""


async def request_schedule_check(
    client: SandboxRunnerClient,
    *,
    check_job_id: str,
    worker_id: str,
    script: str,
    scheduled_for: str,
) -> tuple[str, int, bool]:
    """向 Runner 提交检查，等待来宾清理和最终回执。"""
    body = {"owner": worker_id, "script": script, "scheduled_for": scheduled_for}
    result = await await_io(
        asyncio.to_thread(client.request_json, "POST", SCHEDULE_CHECK_ROUTE.format(job_id=check_job_id), timeout=40, payload=body)
    )
    output, exit_code, truncated = result.get("output"), result.get("exit_code"), result.get("truncated")
    if not isinstance(output, str) or type(exit_code) is not int or type(truncated) is not bool:
        raise UpstreamError("沙盒返回了无效检查结果")
    return output, exit_code, truncated


def schedule_check_argv(*, script: str, scheduled_for: str) -> list[str]:
    """构造两种沙盒使用的固定命令，保留脚本和输入参数边界。"""
    return ["/usr/bin/python3", "-I", "-c", _SCRIPT_LAUNCHER, script, scheduled_for]
