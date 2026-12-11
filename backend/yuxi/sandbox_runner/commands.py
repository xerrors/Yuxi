"""独立于 Agent Worker 的模型命令消费、控制和恢复。"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from yuxi.infrastructure.redis import close_async_redis_client
from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.infrastructure.worker_health import (
    SANDBOX_HEALTH_INTERVAL_SECONDS,
    SANDBOX_HEALTH_KEY,
    SANDBOX_HEALTH_TTL_SECONDS,
    publish_worker_health,
)
from yuxi.modules.agents.repositories.session_commands import RunnerCommandRepository
from yuxi.modules.sandbox.command_result import CommandOutput, OutputSnapshot
from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest, ProcessProbeResult, confirm_command_exit
from yuxi.modules.workspace.paths import normalize_workdir_path

if TYPE_CHECKING:
    from yuxi.modules.sandbox.provider import SandboxProvider

logger = logging.getLogger(__name__)
_POLL_SECONDS = 0.5


@asynccontextmanager
async def sandbox_consumer(runner: SandboxCommandRunner, *, readiness_probe: Callable[[], object] | None = None):
    """轮询持久命令；执行槽占满后仍独立续租并检查停止。"""
    probe = readiness_probe or runner.backend.health
    tasks: dict[str, asyncio.Task[None]] = {}
    control_ready = asyncio.Event()
    control_at = 0.0

    async def control() -> None:
        """完成一次数据库维护后再从空闲槽领取待启动命令。"""
        nonlocal control_at
        while True:
            try:
                await runner.maintain()
                for command_id, task in tuple(tasks.items()):
                    if task.done():
                        tasks.pop(command_id)
                        if not task.cancelled() and (exc := task.exception()) is not None:
                            logger.error("沙盒命令处理失败: command=%s error_type=%s", command_id, type(exc).__name__)
                available = runner.max_jobs - len(tasks)
                if available:
                    candidates = await asyncio.to_thread(runner.repository.pending_candidates, available, exclude=list(tasks))
                    for candidate in candidates:
                        tasks[candidate["id"]] = asyncio.create_task(runner.process(candidate))
                control_at = asyncio.get_running_loop().time()
                control_ready.set()
            except Exception:
                logger.exception("沙盒命令轮询失败")
            await asyncio.sleep(_POLL_SECONDS)

    async def heartbeat() -> None:
        """核实后端及数据库轮询均可用后续写短租约。"""
        loop = asyncio.get_running_loop()
        identity = secrets.token_hex(16)
        await control_ready.wait()
        while True:
            started_at = loop.time()
            try:
                await asyncio.to_thread(probe)
                if loop.time() - control_at <= SANDBOX_HEALTH_INTERVAL_SECONDS:
                    async with asyncio.timeout(2):
                        await publish_worker_health(SANDBOX_HEALTH_KEY, identity, SANDBOX_HEALTH_TTL_SECONDS)
            except Exception:
                logger.exception("沙盒消费者心跳失败")
            await asyncio.sleep(max(0, started_at + SANDBOX_HEALTH_INTERVAL_SECONDS - loop.time()))

    control_task = asyncio.create_task(control())
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        control_task.cancel()
        heartbeat_task.cancel()
        await asyncio.gather(control_task, heartbeat_task, return_exceptions=True)
        await runner.close(tuple(tasks.values()))
        await close_async_redis_client()


class SandboxCommandRunner:
    """处理数据库中的持久命令，独立调度执行、停止与恢复。"""

    def __init__(
        self,
        backend: SandboxProvider,
        repository: RunnerCommandRepository,
        *,
        max_jobs: int,
    ) -> None:
        if not 1 <= max_jobs <= 256:
            raise ValueError("SANDBOX_COMMAND_MAX_JOBS 超出支持范围")
        self._output_budget = get_int_env("SANDBOX_MAX_OUTPUT_BYTES", 262144)
        if not 1 <= self._output_budget <= 160 * 1024 * 1024:
            raise ValueError("SANDBOX_MAX_OUTPUT_BYTES 超出支持范围")
        self.backend = backend
        self.repository = repository
        self._execution = ThreadPoolExecutor(max_workers=max_jobs, thread_name_prefix="sandbox-command")
        self._control = ThreadPoolExecutor(max_workers=max(4, min(max_jobs, 16)), thread_name_prefix="sandbox-control")
        # 停止探针单独排队，探针卡住时控制池仍可强制隔离。
        self._stop_control = ThreadPoolExecutor(max_workers=min(max_jobs, 8), thread_name_prefix="sandbox-stop")
        self._active: dict[str, ActiveCommand] = {}
        self._recoveries: set[str] = set()
        self._background: set[asyncio.Task[None]] = set()
        self._max_jobs = max_jobs
        self._next_sweep = 0.0
        self._closing = False

    @property
    def max_jobs(self) -> int:
        """返回消费与恢复共用的执行槽上限。"""
        return self._max_jobs

    async def process(self, candidate: dict) -> None:
        """校验并准备候选命令，只有领取成功才允许启动。"""
        command_id = candidate["id"]
        if command_id in self._active or self._closing:
            return
        try:
            request = self._request(candidate)
        except (TypeError, ValueError) as exc:
            self._warning("命令参数无效", command_id, exc)
            await asyncio.to_thread(self.repository.reject_start, command_id)
            return

        loop = asyncio.get_running_loop()
        identity = request.identity
        active = ActiveCommand(identity, CommandOutput(self._output_budget), loop.create_future())
        self._active[command_id] = active
        try:
            # 停止与执行流独立唤醒同一个结算者，卡住的输出连接不能阻止升级。
            execution = loop.run_in_executor(self._execution, self._execute, request, active, candidate, loop)
            await asyncio.wait((execution, active.stop_requested), return_when=asyncio.FIRST_COMPLETED)
            if active.launch_state is None:
                if not self._closing:
                    await asyncio.to_thread(self.repository.reject_start, command_id)
                return
            result = await self._resolve_exit(active)
            snapshot = await active.final_output(execution)
            result = confirm_command_exit(result, active.supervisor_exit_code)
            await self._finish(identity, active.resource, result, snapshot)
        finally:
            self._active.pop(command_id, None)

    async def maintain(self) -> None:
        """续租活动命令、补查停止请求，并接管失联命令的清理责任。"""
        claimed = {command_id: active for command_id, active in self._active.items() if active.launch_state is not None}
        if claimed:
            states = await asyncio.to_thread(self.repository.heartbeat, list(claimed))
            for command_id, cancel in states.items():
                active = claimed[command_id]
                if cancel and not active.stop_requested.done():
                    active.stop_requested.set_result(None)
                if active.output.snapshot.position > active.published and (active.flush is None or active.flush.done()):
                    active.flush = self._track(self._flush_output(active))

        if time.monotonic() < self._next_sweep or self._closing:
            return
        self._next_sweep = time.monotonic() + 2
        await asyncio.to_thread(self.repository.expire_starting, limit=self._max_jobs)
        capacity = self._max_jobs - len(self._recoveries)
        if capacity:
            rows = await asyncio.to_thread(self.repository.recover, capacity, exclude=list(self._recoveries))
            for row in rows:
                self._recoveries.add(row["id"])
                self._track(self._recover(row))

    async def close(self, processing: tuple[asyncio.Task[None], ...] = ()) -> None:
        """停止执行协程后探测每个已领取的进程，超时由新执行器接管。"""
        self._closing = True
        active_commands = tuple(self._active.values())
        tasks = (*processing, *self._background)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(self._probe_after_shutdown(active) for active in active_commands if active.launch_state is not None))
        self._execution.shutdown(wait=False, cancel_futures=True)
        self._control.shutdown(wait=False, cancel_futures=True)
        self._stop_control.shutdown(wait=False, cancel_futures=True)

    def _request(self, candidate: dict) -> CommandRequest:
        """校验持久命令参数、当前用户环境和可信 Workdir。"""
        identity = CommandIdentity(candidate["id"], candidate["uid"], candidate["thread_id"])
        envs = candidate["env"]
        command = candidate["command"]
        timeout = candidate["timeout_seconds"]
        workdir = candidate["workdir"]
        if not command or "\x00" in command or not 1 <= timeout <= 3600:
            raise ValueError("持久命令参数无效")
        if not isinstance(envs, dict) or any(
            not key or "=" in key or "\x00" in key or not isinstance(value, str) or "\x00" in value for key, value in envs.items()
        ):
            raise ValueError("持久命令环境无效")
        return CommandRequest(identity, normalize_workdir_path(workdir), timeout, command, envs)

    def _execute(self, request: CommandRequest, active: ActiveCommand, candidate: dict, loop: asyncio.AbstractEventLoop) -> bool:
        """在启动边界提交一次性领取，返回执行流是否正常读完。"""
        identity = active.identity

        def claim() -> bool:
            """提交领取后立即复核取消标记。"""
            if self._closing or not self.repository.claim(candidate, resource):
                return False
            active.launch_state = "checking"
            active.launch_state = self.repository.launch_state(identity.command_id)
            return active.launch_state == "allowed" and not self._closing

        def started(pgid: int) -> None:
            """控制侧收到独立启动帧后，即可用该进程组核对原 VM 的回执。"""
            process_ref = {**resource, "pgid": pgid}
            active.resource = process_ref
            loop.call_soon_threadsafe(self._publish_process, identity.command_id, process_ref)

        try:
            resource = self.backend.prepare_managed(request, secrets.token_hex(16))
            active.resource = resource
            # Cube 通过 envd 返回退出码，Container 在探针中核对 Docker exec。
            active.supervisor_exit_code = self.backend.execute_managed(request, resource, active.output.append, claim, started)
            return True
        except Exception as exc:
            self._warning("命令执行流未确认", identity.command_id, exc)
            return False
        finally:
            active.output.append(b"", final=True)

    def _publish_process(self, command_id: str, resource: dict) -> None:
        """进程组出现后独立写入，不阻塞 envd 输出接收。"""
        persist = asyncio.to_thread(self.repository.record_process, command_id, resource)
        self._track(persist)

    async def _flush_output(self, active: ActiveCommand) -> None:
        """数据库慢写只延迟发布，不阻塞执行输出来流或控制线程。"""
        snapshot = active.output.snapshot
        command_id = active.identity.command_id
        try:
            await asyncio.to_thread(self.repository.publish_output, command_id, snapshot)
            active.published = snapshot.position
        except Exception as exc:
            self._warning("命令输出暂未写入", command_id, exc)

    async def _resolve_exit(self, active: ActiveCommand) -> ProcessProbeResult:
        """领取后、启动前被撤销的命令没有进程，其余情况必须向原环境核实。"""
        if active.launch_state == "cancelled":
            return ProcessProbeResult("cancelled")
        if active.launch_state == "stale":
            return ProcessProbeResult("unknown")
        return await self._settle(active.identity, active.resource, "inspect", active.stop_requested)

    async def _settle(
        self, identity: CommandIdentity, resource: dict | None, mode: str, stop_requested: asyncio.Future[None] | None = None
    ) -> ProcessProbeResult:
        """回读真实退出；断流或停止未核实时执行同组收尾，再尝试隔离。"""
        if resource is None:
            return ProcessProbeResult("unknown", cleanup_pending=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        for attempt in range(4):
            # 每轮都复查新到的取消。断流后先查两次自然退出，再清理仍在运行的进程。
            stopping = stop_requested is not None and stop_requested.done()
            if stopping:
                mode = "cancelled"
            elif mode == "inspect" and attempt >= 2:
                mode = "unknown"
            pool = self._control if mode == "inspect" else self._stop_control
            try:
                async with asyncio.timeout_at(deadline):
                    result = await loop.run_in_executor(pool, self.backend.probe_managed, identity, resource, mode)
                if result.status != "running":
                    return result
            except TimeoutError:
                break
            except Exception as exc:
                self._warning("命令退出状态未确认", identity.command_id, exc)
            await asyncio.sleep(0.25)
        try:
            async with asyncio.timeout(10):
                return await loop.run_in_executor(self._control, self.backend.isolate_managed, identity, resource)
        except Exception as exc:
            self._warning("命令资源隔离未确认", identity.command_id, exc)
            return ProcessProbeResult("unknown", cleanup_pending=True)

    async def _finish(self, identity: CommandIdentity, resource: dict | None, result: ProcessProbeResult, snapshot: OutputSnapshot) -> None:
        """写入终态和末段输出；未核实的资源交给恢复环。"""
        while not self._closing:
            try:
                changed = await asyncio.to_thread(self.repository.finish, identity.command_id, result, snapshot)
                break
            except Exception as exc:
                self._warning("命令终态暂未写入", identity.command_id, exc)
                await asyncio.sleep(2)
        else:
            return
        if not changed:
            return
        if result.cleanup_pending:
            return
        try:
            await asyncio.get_running_loop().run_in_executor(self._control, self.backend.release_managed, identity, resource)
        except Exception as exc:
            self._warning("命令环境释放待维护", identity.command_id, exc)

    async def _recover(self, row: dict) -> None:
        """失联执行只探测和停止原进程，绝不重放命令。"""
        identity = CommandIdentity(row["id"], row["uid"], row["thread_id"])
        try:
            mode = "cancelled" if row["cancel_requested_at"] is not None else "unknown"
            resource = row["process_ref"]
            result = await self._settle(identity, resource, mode)
            await self._finish(identity, resource, result, OutputSnapshot(incomplete=True))
        finally:
            self._recoveries.discard(identity.command_id)

    async def _probe_after_shutdown(self, active: ActiveCommand) -> None:
        """关闭连接可能发生在启动竞态中，保留来宾停止标记用于拦截迟到启动。"""
        try:
            async with asyncio.timeout(10):
                await asyncio.get_running_loop().run_in_executor(
                    self._stop_control, self.backend.probe_managed, active.identity, active.resource, "unknown"
                )
        except Exception as exc:
            self._warning("关停时命令状态未确认", active.identity.command_id, exc)

    def _track(self, coroutine) -> asyncio.Task[None]:
        """持有控制任务直到其完成并观察任务异常。"""
        task = asyncio.create_task(coroutine)
        self._background.add(task)

        def completed(future):
            self._background.discard(future)
            if not future.cancelled() and (exc := future.exception()) is not None:
                self._warning("命令控制任务失败", "-", exc)

        task.add_done_callback(completed)
        return task

    @staticmethod
    def _warning(operation: str, command_id: str, exc: Exception) -> None:
        """不记录命令文本、来宾输出、环境变量或连接凭据。"""
        logger.warning("%s: command=%s error_type=%s", operation, command_id, type(exc).__name__)


@dataclass
class ActiveCommand:
    """执行线程拥有输出流，控制协程采样不可变快照并处理已提交的停止。"""

    identity: CommandIdentity
    output: CommandOutput
    stop_requested: asyncio.Future[None]
    resource: dict | None = None
    launch_state: str | None = None
    supervisor_exit_code: int | None = None
    published: int = 0
    flush: asyncio.Task[None] | None = None

    async def final_output(self, execution: asyncio.Future[bool]) -> OutputSnapshot:
        """退出探针可能先于 EOF 返回，最多等一秒收齐尾段。"""
        if not execution.done():
            await asyncio.wait((execution,), timeout=1)
        snapshot = self.output.snapshot
        if execution.done() and execution.result():
            return snapshot
        return replace(snapshot, incomplete=True)
