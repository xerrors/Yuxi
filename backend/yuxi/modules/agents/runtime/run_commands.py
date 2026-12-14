"""模型命令的登记、等待和停止请求。"""

from __future__ import annotations

import asyncio
import json
from uuid import NAMESPACE_URL, uuid5

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.repositories.session_commands import SessionCommandRepository
from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.command_result import ACTIVE_COMMAND_STATES, CommandReceipt
from yuxi.modules.sandbox.models import COMMAND_CLAIM_WINDOW_SECONDS
from yuxi.shared.errors import UpstreamError

EXECUTE_TOOL_NAME = "execute"
_DATABASE_TIMEOUT_SECONDS = 3
_RESULT_POLL_SECONDS = 0.5


class SandboxConsumerUnavailable(RuntimeError):
    """运行器未就绪，无法登记新命令。"""


class RunCommands:
    """启动由当前 attempt 授权，查询和停止仅限同一对话。"""

    def __init__(self, context: BaseContext):
        """使用 Worker 装配的可信 Run、对话及认证范围。"""
        if not (context.run_id and context.worker_id and context.turn_id and context.actor_scope):
            raise ValueError("沙盒命令缺少可信执行身份")
        self.run_id = context.run_id
        self.owner = context.worker_id
        self.turn_id = context.turn_id
        self.thread_id = context.thread_id
        self.scope = (context.actor_scope.uid, context.actor_scope.app_id, context.thread_id)

    def command_id(self, message_id: str, call_id: str) -> str:
        """标识 checkpoint 中的一次模型调用，跨 attempt 保持稳定。"""
        identity = json.dumps(["yuxi:execute", self.thread_id, self.turn_id, message_id, call_id])
        return uuid5(NAMESPACE_URL, identity).hex

    async def execute(self, command_id: str, command: str, timeout: int, wait_seconds: int) -> CommandReceipt:
        """登记一次，按原领取时间计算结果等待。"""
        await self._register(command_id, command, timeout)
        return await self._wait_result(command_id, wait_seconds, cursor=0, wait_from_claim=True)

    async def wait(self, command_id: str, wait_seconds: int, cursor: int) -> CommandReceipt:
        """按本次调用的期限和指定游标读取，查询不修改命令。"""
        return await self._wait_result(command_id, wait_seconds, cursor)

    async def summaries(self) -> list[dict]:
        """返回活跃及最近命令的摘要。"""
        async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
            return await SessionCommandRepository(db).list(*self.scope)

    async def stop(self, command_id: str) -> dict:
        """提交指定命令的停止意图，由 Runner 心跳读取。"""
        async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
            row = await SessionCommandRepository(db).stop(*self.scope, command_id, run_id=self.run_id, owner=self.owner)
        return {
            "status": row.status,
            "exit_code": row.exit_code,
            "cancel_requested": row.cancel_requested_at is not None,
        }

    async def _register(self, command_id: str, command: str, timeout: int) -> None:
        """仅新登记依赖消费者就绪，已有许可仍可重放原结果。"""
        try:
            async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS):
                await SandboxClient().prepare_command(self.scope[0])
        except (UpstreamError, TimeoutError) as exc:
            async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
                if await SessionCommandRepository(db).registered_run_id(*self.scope, command_id) is not None:
                    return
            raise SandboxConsumerUnavailable("沙盒命令执行器未就绪") from exc

        async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
            await SessionCommandRepository(db).register(
                *self.scope,
                command_id,
                self.run_id,
                self.owner,
                command,
                timeout,
            )

    async def _wait_result(self, command_id: str, wait_seconds: int, cursor: int, *, wait_from_claim: bool = False) -> CommandReceipt:
        """有界回查状态，返回时从同一快照读取输出及游标。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
                row, db_now = await SessionCommandRepository(db).get_with_clock(*self.scope, command_id, include_output=False)
            if not 0 <= cursor <= row.output_position:
                raise ValueError("Cursor must be between zero and the latest output position.")
            if row.status not in ACTIVE_COMMAND_STATES:
                break

            if wait_from_claim and row.status == "starting":
                # 首次等待给 Runner 单独的接手时间。过期时由数据库和领取事务裁决。
                remaining = COMMAND_CLAIM_WINDOW_SECONDS - (db_now - row.started_at).total_seconds()
                if remaining <= 0:
                    async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
                        row = await SessionCommandRepository(db).expire_start(*self.scope, command_id)
                    if row.status not in ACTIVE_COMMAND_STATES:
                        return CommandReceipt.read(row, cursor)
                    # Runner 可能刚刚接手。重新读记录，使用实际接手时间。
                    continue
            elif wait_from_claim:
                remaining = wait_seconds - (db_now - row.claimed_at).total_seconds()
            else:
                remaining = deadline - loop.time()

            if remaining <= 0:
                break
            await asyncio.sleep(min(_RESULT_POLL_SECONDS, remaining))

        async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS), pg_manager.get_async_session_context() as db:
            row, _ = await SessionCommandRepository(db).get_with_clock(*self.scope, command_id)
        return CommandReceipt.read(row, cursor)
