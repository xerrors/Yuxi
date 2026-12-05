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
from yuxi.modules.agents.repositories.session_commands import COMMAND_FOREGROUND_WAIT_SECONDS, OBSERVER_TIMEOUT, SessionCommandRepository
from yuxi.modules.agents.runtime.sandbox.command_result import CommandResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

DEFAULT_COMMAND_WAIT_SECONDS = 30
MAX_COMMAND_WAIT_SECONDS = 300
_CLAIM_POLL_SECONDS = 0.5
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

    async def execute(self, message_id, call_id, command, timeout, backend, wait_seconds=COMMAND_FOREGROUND_WAIT_SECONDS):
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
                    return command_id, await repo.read_new_output(*self.scope, command_id, (command_id, call_id), replay_execute=True)

            execution = asyncio.create_task(asyncio.to_thread(backend.execute_model_command, command, seconds, command_id, cancelled))
            receipt = await self._foreground_receipt(execution, command_id, wait_seconds, call_id)
            if receipt.status == "running":
                monitor = asyncio.create_task(self._observe(execution, command_id, cancelled))
                _observers.add(monitor)
                monitor.add_done_callback(_observers.discard)
                execution = None
            elif execution.done():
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

    async def wait(self, command_id, wait_seconds: int = DEFAULT_COMMAND_WAIT_SECONDS, message_id=None, call_id=None):
        """终态提前交付；等待结束时再读一次，并提交本次交付的位置。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        key = (self.command_id(message_id, "wait"), call_id) if call_id else None
        try:
            while True:
                final_poll = loop.time() >= deadline
                async with asyncio.timeout(wait_seconds), pg_manager.get_async_session_context() as db:
                    result = await SessionCommandRepository(db).read_new_output(*self.scope, command_id, key, deliver_running=final_poll)
                if result is not None:
                    return result
                await asyncio.sleep(min(1, max(0, deadline - loop.time())))
        except ResourceNotFoundError:
            return None
        except PoolTimeoutError as error:
            raise TimeoutError from error

    async def summaries(self):
        """为模型提供可用于领取原结果的编号和状态。"""
        async with pg_manager.get_async_session_context() as db:
            return await SessionCommandRepository(db).list(*self.scope)

    def cancel_foreground(self):
        """运行结束只取消尚未交付给对话的执行。"""
        for cancelled in self._foreground:
            cancelled.set()

    async def _foreground_receipt(self, execution, command_id, wait_seconds, call_id):
        """按接手阶段等待，到点后在原 Run 锁内判定关闭或交接。"""
        while True:
            async with pg_manager.get_async_session_context() as db:
                repo = SessionCommandRepository(db)
                if execution.done():
                    return await repo.settle_foreground(command_id, self.owner, execution.result(), call_id)
                claimed, remaining = await repo.foreground_wait(command_id, self.owner, wait_seconds)
                if remaining <= 0:
                    # 窗口边界可能刚提交领取。拿到同一把 Run 锁后再读一次。
                    await self._lock_run(db)
                    claimed, remaining = await repo.foreground_wait(command_id, self.owner, wait_seconds)
                    if execution.done() or remaining <= 0:
                        result = execution.result() if execution.done() else None
                        return await repo.settle_foreground(command_id, self.owner, result, call_id)
            await asyncio.wait({execution}, timeout=remaining if claimed else min(remaining, _CLAIM_POLL_SECONDS))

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
