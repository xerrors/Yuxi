"""对话命令和同步请求共用执行、停止与失联恢复。"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from yuxi.infrastructure.filesystem import await_io
from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.modules.sandbox.command_result import CommandOutput, OutputSnapshot
from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest, Operation, ProcessProbeResult, confirm_command_exit
from yuxi.modules.sandbox.provider import ProcessSpec, SandboxProvider
from yuxi.modules.sandbox.repositories.executions import ExecutionRepository
from yuxi.modules.sandbox.skills import cleanup_request_workspace
from yuxi.shared.errors import StateConflictError, UpstreamError

logger = logging.getLogger(__name__)
_POLL_SECONDS = 0.5
_PROBE_INTERVAL = 5
_MAX_AGE = 10


@asynccontextmanager
async def sandbox_consumer(runner: SandboxCommandRunner, *, readiness_probe: Callable[[], None]):
    """轮询持久命令；执行槽占满后仍独立续租并检查停止。"""
    tasks: dict[str, asyncio.Task[None]] = {}
    loop = asyncio.get_running_loop()
    control_at = backend_at = float("-inf")

    def is_ready() -> bool:
        """轮询和后端探测都须在本进程近期成功，执行槽满仍可响应。"""
        return loop.time() - min(control_at, backend_at) <= _MAX_AGE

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
                        tasks[candidate.identity.command_id] = asyncio.create_task(runner.process(candidate))
                control_at = loop.time()
            except Exception as exc:
                control_at = float("-inf")
                logger.error("沙盒命令轮询失败: error_type=%s", type(exc).__name__)
            await asyncio.sleep(_POLL_SECONDS)

    async def check_backend() -> None:
        """慢探针不能阻塞命令续租或取消。"""
        nonlocal backend_at
        while True:
            started_at = loop.time()
            try:
                await asyncio.to_thread(readiness_probe)
                backend_at = loop.time()
            except Exception as exc:
                backend_at = float("-inf")
                logger.error("沙盒就绪探测失败: error_type=%s", type(exc).__name__)
            await asyncio.sleep(max(0, started_at + _PROBE_INTERVAL - loop.time()))

    polling = asyncio.create_task(control())
    checking = asyncio.create_task(check_backend())
    try:
        yield is_ready
    finally:
        polling.cancel()
        checking.cancel()
        await asyncio.gather(polling, checking, return_exceptions=True)
        await runner.close(tuple(tasks.values()))


class SandboxCommandRunner:
    """处理数据库中的持久命令，独立调度执行、停止与恢复。"""

    def __init__(
        self,
        backend: SandboxProvider,
        repository: ExecutionRepository,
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
        self._requests = ThreadPoolExecutor(max_workers=max_jobs, thread_name_prefix="sandbox-request")
        self._control = ThreadPoolExecutor(max_workers=max(4, min(max_jobs, 16)), thread_name_prefix="sandbox-control")
        # 停止探针单独排队，探针卡住时控制池仍可强制隔离。
        self._stop_control = ThreadPoolExecutor(max_workers=min(max_jobs, 8), thread_name_prefix="sandbox-stop")
        self._active: dict[str, ActiveCommand] = {}
        self._recoveries: set[str] = set()
        self._background: set[asyncio.Task[None]] = set()
        self.max_jobs = max_jobs
        self._next_sweep = 0.0
        self._closing = False

    async def process(self, request: CommandRequest) -> None:
        """使用发现时已校验的命令快照，领取成功后才允许启动。"""
        if not self._closing and request.identity.command_id not in self._active:
            await self._run(request)

    async def run(self, request: Operation) -> dict:
        """断开时请求停止并等待结算。同步结果只返回给这次请求。"""
        if self._closing:
            raise UpstreamError("沙盒服务暂不可用，请稍后重试")
        stop = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(self._run(request, stop))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not stop.done():
                stop.set_result(None)
            try:
                await await_io(task)
            except Exception:
                pass
            raise

    async def _run(self, request: CommandRequest | Operation, stop: asyncio.Future | None = None) -> dict | None:
        """从启动许可到清理确认只有一条路径，输出落库只面向对话。"""
        loop = asyncio.get_running_loop()
        identity = request.identity
        command_id = identity.command_id
        temporary = isinstance(request, Operation)
        process = ProcessSpec.from_request(request, command_output_budget=self._output_budget)
        active = ActiveCommand(identity, CommandOutput(process.output_budget), stop or loop.create_future())
        self._active[command_id] = active
        try:
            if temporary:
                await asyncio.to_thread(self.repository.register_request, command_id, identity.uid, request.timeout, request.request_key)
            pool = self._requests if temporary else self._execution
            execution = loop.run_in_executor(pool, self._execute, request, process, active, loop)
            await asyncio.wait((execution, active.stop_requested), return_when=asyncio.FIRST_COMPLETED)
            if active.launch_state in {None, "prepared"}:
                # 准备期间断开仍须等准备线程退出，避免释放占用后迟到的启动。
                await execution
            if active.launch_state is None:
                if temporary:
                    await asyncio.to_thread(self.repository.discard_request, command_id)
                    if active.error:
                        raise active.error
                    raise UpstreamError("沙盒操作未启动")
                if not self._closing:
                    await asyncio.to_thread(self.repository.reject_start, command_id)
                return None
            result = await self._resolve_exit(active)
            snapshot = await active.final_output(execution)
            result = confirm_command_exit(result, active.supervisor_exit_code)
            abandoned = request.request_key if temporary and active.stop_requested.done() else None
            settled = await self._finish(identity, active.resource, result, snapshot, abandoned=abandoned)
            if temporary:
                if active.error:
                    raise active.error
                if not settled or snapshot.incomplete or result.status not in {"exited", "timed_out"}:
                    raise UpstreamError("沙盒操作未取得可靠结果")
                return {
                    "output": snapshot.tail,
                    "exit_code": 124 if result.status == "timed_out" else result.exit_code,
                    "truncated": snapshot.truncated,
                }
        finally:
            self._active.pop(command_id, None)

    async def maintain(self) -> None:
        """续租活动命令、补查停止请求，并接管失联命令的清理责任。"""
        claimed = {
            command_id: active
            for command_id, active in self._active.items()
            if active.launch_state is not None or active.identity.kind == "request"
        }
        if claimed:
            states = await asyncio.to_thread(self.repository.heartbeat, list(claimed))
            for command_id, cancel in states.items():
                active = claimed[command_id]
                if cancel and not active.stop_requested.done():
                    active.stop_requested.set_result(None)
                if (
                    active.identity.kind == "session"
                    and active.output.snapshot.position > active.published
                    and (active.flush is None or active.flush.done())
                ):
                    active.flush = self._track(self._flush_output(active))

        if time.monotonic() < self._next_sweep or self._closing:
            return
        self._next_sweep = time.monotonic() + 2
        await asyncio.to_thread(self.repository.expire_starting, limit=self.max_jobs)
        capacity = self.max_jobs - len(self._recoveries)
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
        self._requests.shutdown(wait=False, cancel_futures=True)
        self._control.shutdown(wait=False, cancel_futures=True)
        self._stop_control.shutdown(wait=False, cancel_futures=True)

    def _execute(
        self, request: CommandRequest | Operation, process: ProcessSpec, active: ActiveCommand, loop: asyncio.AbstractEventLoop
    ) -> bool:
        """在启动边界提交一次性领取，返回执行流是否正常读完。"""
        identity = active.identity

        def claim() -> bool:
            """提交领取后立即复核取消标记。"""
            if isinstance(request, Operation):
                if request.authorize and request.authorize() != identity.uid:
                    raise StateConflictError("执行许可已失效")
            elif self._closing or not self.repository.claim(request, resource):
                return False
            active.launch_state = "checking"
            active.launch_state = self.repository.launch_state(identity.command_id)
            if self._closing or active.stop_requested.done():
                active.launch_state = "cancelled"
            return active.launch_state == "allowed"

        def started(pgid: int) -> None:
            """控制侧收到独立启动帧后，即可用该进程组核对原 VM 的回执。"""
            process_ref = {**resource, "pgid": pgid}
            active.resource = process_ref
            loop.call_soon_threadsafe(self._publish_process, identity.command_id, process_ref)

        try:
            if isinstance(request, Operation):
                if self._closing or active.stop_requested.done():
                    return False
                if request.authorize and request.authorize() != identity.uid:
                    raise StateConflictError("执行许可已失效")
            resource = self.backend.prepare_managed(process, secrets.token_hex(16))
            active.resource = resource
            if isinstance(request, Operation):
                if not self.repository.claim_request(identity.command_id, resource):
                    self.backend.release_managed(identity, resource)
                    return False
                active.launch_state = "prepared"
                if active.stop_requested.done() or self._closing:
                    return False
            # Cube 通过 envd 返回退出码，Container 在探针中核对 Docker exec。
            active.supervisor_exit_code = self.backend.execute_managed(process, resource, active.output.append, claim, started)
            return True
        except Exception as exc:
            active.error = exc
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
        if active.launch_state in {"cancelled", "prepared"}:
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

    async def _finish(
        self,
        identity: CommandIdentity,
        resource: dict | None,
        result: ProcessProbeResult,
        snapshot: OutputSnapshot,
        *,
        abandoned: str | None = None,
    ) -> bool:
        """写入终态和末段输出；未核实的资源交给恢复环。"""
        temporary = identity.kind == "request"
        if temporary and not result.cleanup_pending:
            try:
                await asyncio.get_running_loop().run_in_executor(self._control, self.backend.release_managed, identity, resource)
                if abandoned:
                    await asyncio.to_thread(cleanup_request_workspace, identity.uid, abandoned)
            except Exception as exc:
                self._warning("同步操作清理尚未确认", identity.command_id, exc)
                result = ProcessProbeResult("unknown", cleanup_pending=True)
        while not self._closing:
            try:
                changed = await asyncio.to_thread(
                    self.repository.finish, identity.command_id, result, OutputSnapshot() if temporary else snapshot
                )
                break
            except Exception as exc:
                self._warning("命令终态暂未写入", identity.command_id, exc)
                await asyncio.sleep(2)
        else:
            return False
        if not changed or result.cleanup_pending:
            return False
        if temporary:
            return True
        try:
            await asyncio.get_running_loop().run_in_executor(self._control, self.backend.release_managed, identity, resource)
        except Exception as exc:
            self._warning("命令环境释放待维护", identity.command_id, exc)
        return True

    async def _recover(self, row: dict) -> None:
        """失联执行只探测和停止原进程，绝不重放命令。"""
        identity = CommandIdentity(row["id"], row["uid"], row["thread_id"], kind=row["kind"])
        try:
            mode = "cancelled" if row["cancel_requested_at"] is not None else "unknown"
            resource = row["process_ref"]
            result = await self._settle(identity, resource, mode)
            await self._finish(identity, resource, result, OutputSnapshot(incomplete=True), abandoned=row.get("request_key"))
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
    error: Exception | None = None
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
