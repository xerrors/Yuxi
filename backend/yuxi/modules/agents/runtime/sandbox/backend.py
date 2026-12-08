"""在用户的沙盒中执行命令。"""

import asyncio
import os
import threading
from dataclasses import dataclass

from yuxi.modules.agents.runtime.sandbox.provider import get_sandbox_provider
from yuxi.modules.workspace.runtime_paths import WORKSPACE_PATH, runtime_workdir_path


@dataclass(frozen=True)
class CommandResult:
    """沙盒返回的命令输出、退出码和截断标记。"""

    output: str
    exit_code: int
    truncated: bool


class UserSandboxBackend:
    """按当前用户和 Project Workdir 执行命令。"""

    def __init__(self, *, uid: str, workdir_path: str | None = None):
        """用户拥有环境，Project Workdir 决定命令的工作目录。"""
        if not str(uid).strip():
            raise ValueError("uid is required")
        self._uid = str(uid)
        self._workdir_path = workdir_path
        self._provider = get_sandbox_provider()
        self._command_timeout_seconds = int(os.environ.get("SANDBOX_EXEC_TIMEOUT_SECONDS", "180"))

    def execute(self, command: str, *, timeout: int | None = None) -> CommandResult:
        """执行命令并等待结果。"""
        return self._execute(command, timeout, threading.Event())

    async def aexecute(self, command: str, *, timeout: int | None = None) -> CommandResult:
        """协程取消通知远端命令，并等待线程完成清理。"""
        cancelled = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(self._execute, command, timeout, cancelled))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                task.exception()
            raise

    def _execute(self, command: str, timeout: int | None, cancelled: threading.Event) -> CommandResult:
        """在指定工作目录执行命令，将执行异常转成失败结果。"""
        try:
            if not isinstance(command, str):
                raise ValueError("command must be text")
            seconds = timeout if timeout is not None else self._command_timeout_seconds
            if seconds <= 0:
                raise ValueError("timeout must be positive")
            cwd = runtime_workdir_path(self._workdir_path) if self._workdir_path else WORKSPACE_PATH
            output, exit_code, truncated = self._provider.execute(
                self._uid,
                command,
                cwd,
                seconds,
                cancelled,
                workdir=self._workdir_path,
            )
            return CommandResult(output=output, exit_code=exit_code, truncated=truncated)
        except Exception as exc:
            message = str(exc) if str(exc) else "执行失败，请核对用户环境"
            return CommandResult(output=f"Error: {type(exc).__name__}: {message}", exit_code=1, truncated=False)
