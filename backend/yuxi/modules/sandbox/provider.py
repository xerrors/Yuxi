"""Runner 调用的沙盒执行与环境维护接口。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest, Operation, ProcessProbeResult
from yuxi.modules.workspace.paths import normalize_workdir_path
from yuxi.modules.workspace.runtime_paths import runtime_workdir_path


class SandboxError(RuntimeError):
    """runner 对调用方暴露的受控错误。"""

    status_code = 500


class SandboxValidationError(SandboxError):
    """请求参数或路径不满足挂载与执行契约。"""

    status_code = 400


@dataclass(frozen=True, slots=True)
class ProcessSpec:
    """后端只接收启动参数。mount 是工作区相对挂载，cwd 是来宾绝对路径。"""

    identity: CommandIdentity
    argv: list[str] = field(repr=False)
    cwd: str
    timeout: int
    output_budget: int
    envs: dict[str, str] = field(repr=False)
    mount: str | None
    network: Literal["none", "bridge", "default"] = "default"

    @classmethod
    def from_request(cls, request: CommandRequest | Operation, *, command_output_budget: int) -> ProcessSpec:
        """在 Runner 内一次性确定 Shell、目录和资源预算，授权与登记仍由 Runner 管理。"""
        if isinstance(request, Operation):
            return cls(
                request.identity,
                request.argv,
                request.cwd,
                request.timeout,
                request.output_budget,
                request.envs,
                mount=request.mount,
                network=request.network,
            )
        try:
            workdir = normalize_workdir_path(request.workdir)
        except ValueError as exc:
            raise SandboxValidationError("workdir 非法") from exc
        return cls(
            request.identity,
            ["/bin/bash", "-lc", request.command],
            runtime_workdir_path(workdir),
            request.timeout,
            command_output_budget,
            request.envs,
            mount=workdir,
        )


class SandboxProvider(Protocol):
    """统一两种后端对命令执行与环境巡检的承诺。"""

    def status(self, uid: str) -> dict:
        """读取环境状态，不创建或唤醒。"""
        ...

    def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """查找仍可能持有可写挂载的用户。"""
        ...

    def vm_stats(self) -> dict[str, int | str]:
        """返回当前部署的运行和总实例数。"""
        ...

    def health(self) -> None:
        """核实运行后端可用，检查失败时抛出异常。"""
        ...

    def prepare_managed(self, process: ProcessSpec, ref: str) -> dict:
        """准备环境并返回原实例的资源句柄。"""
        ...

    def execute_managed(
        self,
        process: ProcessSpec,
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
