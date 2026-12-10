"""Runner 调用的沙盒执行与环境维护接口。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest, ProcessProbeResult


class SandboxProvider(Protocol):
    """统一两种后端对命令执行与环境巡检的承诺。"""

    def health(self) -> dict:
        """核实运行后端可用。"""
        ...

    def prepare_managed(self, request: CommandRequest, ref: str) -> dict:
        """准备环境并返回原实例的资源句柄。"""
        ...

    def execute_managed(
        self,
        request: CommandRequest,
        resource: dict,
        observe: Callable[[bytes], None],
        before_start: Callable[[], bool],
        process_started: Callable[[int], None],
    ) -> int | None:
        """实际启动前复核领取许可，并回报可确认的进程与输出。"""
        ...

    def probe_managed(self, identity: CommandIdentity, resource: dict, mode: str) -> ProcessProbeResult:
        """在原实例上核对或停止进程组。"""
        ...

    def isolate_managed(self, identity: CommandIdentity, resource: dict) -> ProcessProbeResult:
        """强制隔离目标进程，并报告未确认的清理责任。"""
        ...

    def release_managed(self, identity: CommandIdentity, resource: dict | None) -> None:
        """终态提交后释放本次命令的临时资源。"""
        ...

    @property
    def maintenance_interval_seconds(self) -> int:
        """返回两轮环境巡检之间的等待时间。"""
        ...

    def maintain_environments(self) -> None:
        """按后端的生命周期策略回收或暂停空闲环境。"""
        ...
