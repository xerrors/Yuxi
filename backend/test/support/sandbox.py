"""隔离执行器测试沿用正式调度和清理流程，仅替换 PostgreSQL 许可存储。"""

from yuxi.sandbox_runner.commands import SandboxCommandRunner


class RequestRepository:
    """捕获占用，拒绝将同步结果带入持久层。"""

    def __init__(self):
        self.pending = set()

    def register_request(self, command_id, uid, timeout, request_key=None):
        self.pending.add(command_id)

    def discard_request(self, command_id):
        self.pending.discard(command_id)

    def claim_request(self, command_id, resource):
        return command_id in self.pending

    def launch_state(self, command_id):
        return "allowed" if command_id in self.pending else "stale"

    def record_process(self, command_id, resource):
        pass

    def finish(self, command_id, result, snapshot):
        assert not snapshot.tail and not snapshot.position
        if not result.cleanup_pending:
            self.pending.remove(command_id)
        return True


async def run_request(provider, operation, repository=None):
    """使用真实执行器完成一次同步请求，退出前回收各线程池。"""
    runner = SandboxCommandRunner(provider, repository or RequestRepository(), max_jobs=1)
    try:
        return await runner.run(operation)
    finally:
        await runner.close()
