"""执行模型命令，并在初次软等待结束后向对话交付原执行。"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar

from sqlalchemy import delete, update

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.session_commands import ACTIVE, OBSERVER_TIMEOUT, SessionCommandRepository
from yuxi.modules.agents.runtime.sandbox.command_result import CommandObservation, CommandResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

COMMAND_WAIT_SECONDS = 30
_observers: set[asyncio.Task] = set()


class RunCommands:
    """启动由当前 attempt 授权，详情和停止由同一对话持有。"""

    def __init__(self, *, run_id: str, worker_id: str, thread_id: str, uid: str, app_id: str | None):
        """保存 worker 准备的可信执行范围。"""
        self.run_id = run_id
        self.owner = worker_id
        self.scope = (uid, app_id, thread_id)
        self.enabled = False
        self._claims = {}
        self._launches = {}
        self._foreground = set()

    def confirm_claim(self, call_id: str, claim: tuple[str, bool]) -> None:
        """在启动许可提交后唤醒相应工具调用。"""
        if self.enabled:
            future = self._claims.setdefault(call_id, asyncio.get_running_loop().create_future())
            if not future.done():
                future.set_result(claim)

    async def execute(self, call_id, command, timeout, backend):
        """只启动首次获准的逻辑调用；重放读取同一执行。"""
        claim = self._claims.setdefault(call_id, asyncio.get_running_loop().create_future())
        command_id, granted = await asyncio.shield(claim)
        launch = self._launches.get(command_id)
        if launch is not None:
            return command_id, await asyncio.shield(launch)
        if not granted:
            row = await self.read(command_id)
            return command_id, self._result(row) if row else CommandResult("unknown")

        consumed = asyncio.get_running_loop().create_future()
        consumed.set_result((command_id, False))
        self._claims[call_id] = consumed
        launch = asyncio.create_task(self._launch(command_id, command, timeout, backend))
        self._launches[command_id] = launch
        launch.add_done_callback(lambda _: self._launches.pop(command_id, None))
        return command_id, await asyncio.shield(launch)

    async def _launch(self, command_id, command, timeout, backend):
        """先等 30 秒，提交对话接管记录后才允许原 Run 正常结束。"""
        observation = CommandObservation(command_id)
        self._foreground.add(observation)
        started = utc_now()
        seconds = backend.command_timeout_seconds if timeout is None else timeout
        uid, app_id, thread_id = self.scope
        foreground_record = False
        try:
            # 执行器在真正开始前领取一次；排队或冷启动跨过软窗口也沿用同一许可。
            async with pg_manager.get_async_session_context() as db:
                db.add(
                    SessionCommand(
                        id=command_id,
                        uid=uid,
                        app_id=app_id,
                        thread_id=thread_id,
                        run_id=self.run_id,
                        owner=self.owner,
                        command=command,
                        timeout_seconds=seconds,
                        started_at=started,
                        observed_at=started,
                        status="starting",
                        output="",
                        truncated=False,
                    )
                )
            foreground_record = True
            execution = asyncio.create_task(asyncio.to_thread(backend.execute_model_command, command, seconds, observation))
            done, _ = await asyncio.wait({execution}, timeout=COMMAND_WAIT_SECONDS)
            if done:
                return execution.result()
            progress = await self._progress(backend, observation)
            if execution.done():
                return execution.result()
            async with pg_manager.get_async_session_context() as db:
                run = await AgentRunRepository(db).lock_output_persistence(self.run_id, worker_id=self.owner, thread_id=thread_id)
                if not run or run.status != "running" or observation.cancelled.is_set():
                    observation.cancelled.set()
                    return CommandResult("unknown")
                await db.execute(
                    update(SessionCommand)
                    .where(SessionCommand.id == command_id)
                    .values(
                        detached=True,
                        observed_at=utc_now(),
                        status=progress.status,
                        output=progress.output.replace("\x00", "�"),
                        truncated=progress.truncated,
                    )
                )
            foreground_record = False
            monitor = asyncio.create_task(self._observe(execution, observation, backend))
            _observers.add(monitor)
            monitor.add_done_callback(_observers.discard)
            return progress
        except BaseException:
            observation.cancelled.set()
            raise
        finally:
            self._foreground.discard(observation)
            if foreground_record:
                async with pg_manager.get_async_session_context() as db:
                    await db.execute(delete(SessionCommand).where(SessionCommand.id == command_id, ~SessionCommand.detached))

    async def _progress(self, backend, observation):
        """收集有界进度；远端退出必须等执行调用确认。"""
        try:
            async with asyncio.timeout(1):
                observation.update(await asyncio.to_thread(backend.observe_model_command, observation))
        except (TimeoutError, OSError):
            pass
        except Exception as exc:
            logger.debug("Command progress unavailable: {}", type(exc).__name__)
        result = observation.snapshot()
        if result.status not in ACTIVE:
            return CommandResult("running", result.output_tail or "", truncated=result.tail_truncated)
        return result

    async def _observe(self, execution, observation, backend):
        """观察已启动的执行，写终态并处理页面提交的单条停止请求。"""
        last_write = utc_now()
        try:
            while True:
                done, _ = await asyncio.wait({execution}, timeout=1)
                result = execution.result() if done else await self._progress(backend, observation)
                try:
                    async with pg_manager.get_async_session_context() as db:
                        stop = await SessionCommandRepository(db).observe(observation.id, self.owner, result)
                except Exception:
                    if utc_now() - last_write >= OBSERVER_TIMEOUT:
                        observation.cancelled.set()
                        logger.exception("后台命令观察者失去持久存储，停止原执行")
                        return
                    logger.exception("保存后台命令状态失败")
                    await asyncio.sleep(1)
                    continue
                last_write = utc_now()
                if done:
                    return
                if stop:
                    observation.cancelled.set()
        finally:
            if not execution.done():
                observation.cancelled.set()

    async def read(self, command_id):
        """读取对话范围内的指定原执行。"""
        async with pg_manager.get_async_session_context() as db:
            try:
                return await SessionCommandRepository(db).get(*self.scope, command_id)
            except ResourceNotFoundError:
                return None

    async def wait(self, command_id):
        """等待原执行，启动时的期限约束本次等待。"""
        while row := await self.read(command_id):
            if row["status"] not in ACTIVE:
                return self._result(row)
            await asyncio.sleep(1)
        return None

    @staticmethod
    def _result(row):
        """从持久事实生成工具结果。"""
        return CommandResult(row["status"], row["output"], row["exit_code"], row["truncated"])

    async def summaries(self):
        """为新一轮模型提供可用于领取结果的编号和状态。"""
        async with pg_manager.get_async_session_context() as db:
            return await SessionCommandRepository(db).list(*self.scope)

    def stop(self):
        """运行结束只取消尚未交付给对话的执行。"""
        for observation in self._foreground:
            observation.cancelled.set()


run_commands: ContextVar[RunCommands | None] = ContextVar("run_commands", default=None)
