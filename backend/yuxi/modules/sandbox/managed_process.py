"""模型命令的来宾进程组协议：宿主拼装参数，来宾回传探针事实。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Literal

# 两种沙盒通过 Python -I -c 运行同一份随包发布的纯标准库源码。
GUEST_COMMAND = files(__package__).joinpath("managed_process_guest.py").read_text(encoding="utf-8")
GUEST_ENV_PREFIX = "YUXI_COMMAND_ENV_"
_GUEST_ARGV = ("/usr/bin/python3", "-I", "-c", GUEST_COMMAND)


@dataclass(frozen=True, slots=True)
class CommandIdentity:
    """一次命令与其可信执行环境的标识。"""

    command_id: str
    uid: str
    environment_key: str


@dataclass(frozen=True, slots=True)
class CommandRequest:
    """一次已预检的启动请求，环境与命令不会进入日志。"""

    identity: CommandIdentity
    workdir: str
    timeout: int
    command: str = field(repr=False)
    envs: dict[str, str] = field(repr=False)

    @property
    def argv(self) -> list[str]:
        """会话命令保持登录 Shell 的执行语义。"""
        return ["/bin/bash", "-lc", self.command]


@dataclass(frozen=True, slots=True)
class ProcessProbeResult:
    """来宾探针确认的进程事实，以及宿主是否仍要清理资源。"""

    status: Literal["running", "exited", "timed_out", "cancelled", "unknown"]
    exit_code: int | None = None
    cleanup_pending: bool = False


def guest_run_command(ref: str, *, argv: list[str], timeout: int) -> list[str]:
    """按原参数边界构造来宾进程组的启动请求。"""
    return [*_GUEST_ARGV, ref, "run", str(timeout), *argv]


def guest_probe_command(ref: str, mode: str, pgid: int | None = None) -> list[str]:
    """构造探针命令，已知原组号时要求来宾核对。"""
    command = [*_GUEST_ARGV, ref, mode]
    if pgid:
        command.append(str(pgid))
    return command


def parse_command_probe(output: bytes) -> ProcessProbeResult:
    """只有符合来宾探针协议的结果可以作为退出事实。"""
    text = output.decode("utf-8")
    try:
        status, exit_code = json.loads(text)
    except (TypeError, ValueError):
        raise RuntimeError("命令状态回执无效") from None
    if status == "exited" and type(exit_code) is int and 0 <= exit_code <= 255:
        return ProcessProbeResult("exited", exit_code)
    if status in ("running", "timed_out", "cancelled", "unknown") and exit_code is None:
        return ProcessProbeResult(status)
    raise RuntimeError("命令状态回执无效")


def confirm_command_exit(result: ProcessProbeResult, supervisor_exit_code: int | None) -> ProcessProbeResult:
    """将独立执行流的退出码与来宾回执交叉核对。"""
    if supervisor_exit_code is None:
        return result
    expected = result.exit_code if result.status == "exited" else None
    if result.status in ("cancelled", "timed_out"):
        expected = 0
    if expected is not None and supervisor_exit_code != expected:
        return ProcessProbeResult("unknown", cleanup_pending=result.cleanup_pending)
    return result
