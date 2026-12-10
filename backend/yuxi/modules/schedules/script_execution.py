"""计划检查的有界脚本执行协议。"""

import asyncio
import hashlib
import threading
from contextlib import suppress

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.sandbox.environment import get_sandbox_provider
from yuxi.modules.schedules.repository import scheduled_check_owner
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.shared.errors import InvalidInputError, StateConflictError, UpstreamError

SCRIPT_MAX_BYTES = 32_768
SCRIPT_OUTPUT_BYTES = 24_576
SCRIPT_TIMEOUT_SECONDS = 20

# 只把 stdout 当成检查结果，脚本从固定 Bash 启动，环境只含检查所需的数据。
SCRIPT_LAUNCHER = """import json, os, sys
request = json.loads(sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read())
os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
os.execve('/bin/bash', ['/bin/bash', '--noprofile', '--norc', '-c', request['script']], {
    'PATH': '/usr/local/bin:/usr/bin:/bin',
    'HOME': '/home/user',
    'LANG': 'C.UTF-8',
    'YUXI_CHECK_CURSOR': json.dumps(request['cursor']),
    'YUXI_CHECK_SCHEDULED_FOR': request['scheduled_for'],
})
"""


async def read_check_script(uid: str, path: str) -> tuple[str, str]:
    """通过本人 Workspace 读取有界普通文件，返回脚本文本和执行摘要。"""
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


def _checked_result(result: dict) -> tuple[str, int, bool]:
    """只接受有界 stdout、整数退出码和截断标记。"""
    output, exit_code, truncated = result.get("output"), result.get("exit_code"), result.get("truncated")
    if not isinstance(output, str) or type(exit_code) is not int or type(truncated) is not bool:
        raise UpstreamError("沙盒返回了无效检查结果")
    return output, exit_code, truncated


async def run_check_script(context, script: str) -> tuple[str, int, bool]:
    """通过部署选定的沙盒执行脚本。日志流不会混入命中结果。"""
    provider = get_sandbox_provider()
    payload = {
        "script": script,
        "cursor": context.payload["cursor"],
        "scheduled_for": context.payload["scheduled_for"],
    }
    if provider.backend == "container":
        # 业务进程没有 Docker socket。Runner 用同一来宾命令协议启动，并在启动前复核租约。
        result = await await_io(asyncio.to_thread(provider.client.check_schedule_script, context.job_id, context.worker_id, payload))
        return _checked_result(result)

    uid = context.payload["uid"]
    digest = hashlib.sha256(script.encode()).hexdigest()
    cancelled = threading.Event()

    def require_check_owner() -> None:
        """Cube 准备完成后、来宾进程启动前，重新确认计划检查权。"""
        owner = scheduled_check_owner(provider.repository.connect, context.job_id, context.worker_id, digest)
        if cancelled.is_set() or owner != uid:
            raise StateConflictError("计划检查作业租约已失效")

    def execute() -> tuple[str, int, bool]:
        """进入 VM 准备前和来宾进程启动前使用同一资格边界。"""
        require_check_owner()
        return provider.run_schedule_check(
            uid,
            payload,
            SCRIPT_TIMEOUT_SECONDS,
            cancelled,
            output_budget=SCRIPT_OUTPUT_BYTES,
            before_start=require_check_owner,
        )

    execution = asyncio.create_task(asyncio.to_thread(execute))
    try:
        return await asyncio.shield(execution)
    except asyncio.CancelledError:
        cancelled.set()
        with suppress(Exception):
            await await_io(execution)
        raise
