"""真实 Cube 专项通过 Runner 的统一入口验证进程与清理。"""

import asyncio
import time

from yuxi.modules.agents.repositories.environment import AgentEnvRepository
from yuxi.modules.sandbox.managed_process import Operation
from yuxi.modules.sandbox.repositories.executions import ExecutionRepository
from yuxi.sandbox_runner.commands import SandboxCommandRunner
from yuxi.sandbox_runner.operations import identity


def ensure_environment(provider, uid):
    """真实 VM 测试在用户锁内创建或恢复实例，以便直接检查来宾状态。"""
    with provider.repository.user_lock(uid) as connection:
        _, environment = provider._ensure(connection, uid)
        return environment


def execute_request(provider, uid, argv, cwd, timeout, cancelled=None):
    """测试线程内驱动正式执行器，传入测试专用的 argv 和取消信号。"""

    async def execute():
        repository = ExecutionRepository(on_released=provider.record_command_release)
        runner = SandboxCommandRunner(provider, repository, max_jobs=1)
        operation = Operation(identity(uid), argv, cwd, timeout, 262144, envs=AgentEnvRepository.load_for_sync_runtime(uid))
        task = asyncio.create_task(runner.run(operation))
        try:
            while not task.done():
                if cancelled and cancelled.is_set():
                    task.cancel()
                    break
                await asyncio.wait((task,), timeout=0.1)
                if not task.done():
                    await asyncio.to_thread(repository.heartbeat, [operation.identity.command_id])
            result = await task
            return result["output"], result["exit_code"], result["truncated"]
        finally:
            await runner.close()

    return asyncio.run(execute())


def recover_request(provider, uid):
    """只加速本测试用户的租约过期，等待实际接管且不重放。"""

    with provider.repository.connect() as conn:
        conn.execute(
            "UPDATE sandbox_executions SET observed_at=now()-interval '1 minute' WHERE uid=%s AND kind='request'",
            (uid,),
        )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with provider.repository.connect() as conn:
            if not conn.execute("SELECT 1 FROM sandbox_executions WHERE uid=%s AND kind='request'", (uid,)).fetchone():
                return
        time.sleep(0.1)
    raise AssertionError("常驻 Runner 未在期限内完成失联请求清理")
