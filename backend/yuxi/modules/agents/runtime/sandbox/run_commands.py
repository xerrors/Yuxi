"""模型命令的登记、软等待和对话后台收尾。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection
from threading import Event
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.session_commands import OBSERVER_TIMEOUT, SessionCommandRepository
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

COMMAND_WAIT_SECONDS = 30
_observers: set[asyncio.Task] = set()


class RunCommands:
    """启动由当前 attempt 授权，结果只归同一对话。"""

    def __init__(
        self,
        *,
        run_id: str,
        worker_id: str,
        turn_id: str,
        thread_id: str,
        uid: str,
        app_id: str | None,
        launched_ids: Collection[str] = (),
    ):
        """保存可信执行范围和接手时尚需核对的命令。"""
        self.run_id = run_id
        self.owner = worker_id
        self.turn_id = turn_id
        self.thread_id = thread_id
        self.scope = (uid, app_id, thread_id)
        self.retry_command_ids: set[str] = set(launched_ids)
        self._foreground: set[Event] = set()

    def command_id(self, message_id, call_id):
        """标识 checkpoint 中的一次模型调用，跨 attempt 保持稳定。"""
        identity = json.dumps(["yuxi:execute", self.thread_id, self.turn_id, message_id, call_id])
        return uuid5(NAMESPACE_URL, identity).hex

    async def execute(self, message_id, call_id, command, timeout, backend):
        """同一 checkpoint 工具调用只登记一次；执行器领取后才允许转后台。"""
        if not message_id:
            raise ValueError("执行命令需要 checkpoint 模型消息身份")
        command_id = self.command_id(message_id, call_id)
        seconds = backend.command_timeout_seconds if timeout is None else timeout
        cancelled = Event()
        self._foreground.add(cancelled)
        execution = None
        try:
            async with pg_manager.get_async_session_context() as db:
                await self._lock_run(db)
                repo = SessionCommandRepository(db)
                registered = await repo.register(*self.scope, command_id, self.run_id, self.owner, command, seconds)
                if not registered:
                    return command_id, await repo.get_result(*self.scope, command_id)

            execution = asyncio.create_task(asyncio.to_thread(backend.execute_model_command, command, seconds, command_id, cancelled))
            done, _ = await asyncio.wait({execution}, timeout=COMMAND_WAIT_SECONDS)
            result = None
            if done:
                execution = None
                result = done.pop().result()
            async with pg_manager.get_async_session_context() as db:
                if result is None:
                    await self._lock_run(db)
                receipt = await SessionCommandRepository(db).settle_foreground(command_id, self.owner, result)
            if execution is not None:
                if receipt.status == "running":
                    monitor = asyncio.create_task(self._observe(execution, command_id, cancelled))
                    _observers.add(monitor)
                    monitor.add_done_callback(_observers.discard)
                    execution = None
                else:
                    cancelled.set()
            return None if receipt.status == "exited" else command_id, receipt
        except BaseException:
            cancelled.set()
            raise
        finally:
            self._foreground.discard(cancelled)
            if execution is not None:
                execution.add_done_callback(_report_execution_failure)

    async def read(self, command_id):
        """读取对话范围内的指定原执行。"""
        async with pg_manager.get_async_session_context() as db:
            try:
                return await SessionCommandRepository(db).get_result(*self.scope, command_id)
            except ResourceNotFoundError:
                return None

    async def wait(self, command_id):
        """每次最多等待 30 秒，到点返回最后一次读取的状态。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + COMMAND_WAIT_SECONDS
        result = None
        try:
            async with asyncio.timeout_at(deadline):
                while result := await self.read(command_id):
                    if result.status != "running":
                        break
                    await asyncio.sleep(1)
        except (TimeoutError, PoolTimeoutError) as error:
            if result is None:
                raise TimeoutError from error
        return result

    async def summaries(self):
        """为模型提供可用于领取原结果的编号和状态。"""
        async with pg_manager.get_async_session_context() as db:
            return await SessionCommandRepository(db).list(*self.scope)

    def cancel_foreground(self):
        """运行结束只取消尚未交付给对话的执行。"""
        for cancelled in self._foreground:
            cancelled.set()

    async def _lock_run(self, db):
        """登记与交接只能由当前有效且未取消的 Run 执行。"""
        run = await AgentRunRepository(db).lock_output_persistence(self.run_id, worker_id=self.owner, thread_id=self.thread_id)
        if not run or run.status != "running":
            raise RuntimeError("沙盒命令需要仍在运行的原 Run")

    async def _observe(self, execution, command_id, cancelled):
        """续写后台命令心跳，终态到达后保存结果。"""
        last_write = utc_now()
        result = None
        try:
            while True:
                if result is None:
                    done, _ = await asyncio.wait({execution}, timeout=1)
                    if done:
                        try:
                            result = execution.result()
                        except Exception:
                            _report_execution_failure(execution)
                            result = CommandResult("unknown")
                try:
                    async with pg_manager.get_async_session_context() as db:
                        await SessionCommandRepository(db).observe(command_id, self.owner, result)
                except Exception:
                    if utc_now() - last_write >= OBSERVER_TIMEOUT:
                        logger.exception("后台命令观察者失去持久存储，停止原执行")
                        return
                    logger.exception("保存后台命令状态失败")
                    await asyncio.sleep(1)
                    continue
                last_write = utc_now()
                if result is not None:
                    return
        finally:
            if not execution.done():
                cancelled.set()
            if result is None:
                execution.add_done_callback(_report_execution_failure)


def _report_execution_failure(task: asyncio.Task[CommandResult]) -> None:
    """领取执行线程的异常，只记录类型以避免泄露命令内容。"""
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("沙盒命令执行失败，异常类型={}", type(error).__name__)
