"""当前 worker attempt 的模型命令交接。"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.runtime.sandbox.backend import UserSandboxBackend
from yuxi.modules.agents.runtime.sandbox.command_result import CommandObservation, CommandResult
from yuxi.modules.agents.runtime.sandbox.context import sandbox_run_owner
from yuxi.shared.errors import UpstreamError

COMMAND_WAIT_SECONDS = 10
PENDING_COMMAND_MODEL_METADATA = "yuxi_pending_command_result"
DEFERRED_COMMAND_TOOLS_METADATA = "yuxi_command_deferred_tools"


@dataclass(slots=True)
class _Command:
    """保留原执行与软等待之间的所有权。"""

    observation: CommandObservation
    task: asyncio.Task[CommandResult]
    outstanding: bool = False


class RunCommands:
    """一段 Run/attempt 的模型命令仅接受同一 Workdir 中的已授权工具调用。"""

    def __init__(self, *, run_id: str, worker_id: str, thread_id: str, uid: str, app_id: str | None, workdir: str):
        """从 worker 准备结果固定命令的可信归属。"""
        self.scope = (run_id, worker_id, thread_id, uid, app_id, workdir)
        self.enabled = False
        self._claims: dict[str, asyncio.Future[tuple[str, bool]]] = {}
        self._commands: dict[str, _Command] = {}

    def confirm_claim(self, call_id: str, claim: tuple[str, bool]) -> None:
        """在审计事务提交后允许原工具调用启动。"""
        if self.enabled:
            future = self._claims.setdefault(call_id, asyncio.get_running_loop().create_future())
            if not future.done():
                future.set_result(claim)

    async def execute(self, call_id: str, command: str, timeout: int | None, backend: UserSandboxBackend) -> tuple[str, CommandResult]:
        """每个获准的逻辑调用只启动一次，软等待结束交还工具控制权。"""
        claim = self._claims.setdefault(call_id, asyncio.get_running_loop().create_future())
        command_id, granted = await asyncio.shield(claim)
        execution = self._commands.get(command_id)
        if execution is None:
            if not granted:
                return command_id, CommandResult("unknown")
            observation = CommandObservation(command_id)
            execution = _Command(
                observation, asyncio.create_task(asyncio.to_thread(backend.execute_model_command, command, timeout, observation))
            )
            self._commands[command_id] = execution

        result = await self._wait(execution, backend)
        if result.status in {"starting", "running"}:
            execution.outstanding = True
        return command_id, result

    async def wait(self, command_id: str, context, backend: UserSandboxBackend) -> CommandResult | None:
        """先核对当前租约和模型运行上下文，再等待本地已登记的执行。"""
        run_id, worker_id, thread_id, uid, app_id, _ = self.scope
        if (
            sandbox_run_owner.get() != (run_id, worker_id)
            or (
                context.run_id,
                context.worker_id,
                context.thread_id,
                context.uid,
                context.actor_scope.app_id,
                context.workdir_relative_path,
            )
            != self.scope
        ):
            return None
        execution = self._commands.get(command_id)
        if execution is None:
            return None
        async with pg_manager.get_async_session_context() as db:
            run = await AgentRunRepository(db).lock_output_persistence(run_id, worker_id=worker_id, thread_id=thread_id)
            if run is None or run.uid != uid or run.app_id != app_id:
                return None
        result = await self._wait(execution, backend)
        if result.status not in {"starting", "running"}:
            execution.outstanding = False
        return result

    def next_outstanding(self) -> str | None:
        """挑选最早已交还模型、仍待领取的命令。"""
        return next((command_id for command_id, execution in self._commands.items() if execution.outstanding), None)

    def stop(self) -> None:
        """Run 退出时通知同 attempt 的执行，原有生命周期负责确认远端清理。"""
        for execution in self._commands.values():
            if not execution.task.done():
                execution.observation.cancelled.set()

    async def _wait(self, execution: _Command, backend: UserSandboxBackend) -> CommandResult:
        """到达软期限读取进度；等待协程的取消不会传播到实际执行。"""
        done, _ = await asyncio.wait({execution.task}, timeout=COMMAND_WAIT_SECONDS)
        if done:
            return execution.task.result()

        observation = execution.observation
        try:
            # 传输堵塞或空闲线程不足时也按时把模型控制权交回。
            async with asyncio.timeout(1):
                observation.update(await asyncio.to_thread(backend.observe_model_command, observation))
        except (TimeoutError, UpstreamError):
            pass
        if execution.task.done():
            return execution.task.result()
        progress = observation.snapshot()
        if progress.status in {"starting", "running"}:
            return progress
        return CommandResult("running", progress.output_tail or "", truncated=progress.tail_truncated)


run_commands: ContextVar[RunCommands | None] = ContextVar("run_commands", default=None)
