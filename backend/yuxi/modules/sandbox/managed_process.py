"""模型命令的来宾进程组协议：宿主拼装参数，来宾回传探针事实。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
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
    environment_key: str | None
    kind: Literal["session", "request"] = "session"

    def __post_init__(self) -> None:
        if self.kind == "session" and self.environment_key:
            return
        if self.kind != "request" or self.environment_key is not None:
            raise ValueError("执行类型与会话归属不一致")


@dataclass(frozen=True, slots=True)
class CommandRequest:
    """一次已预检的启动请求，环境与命令不会进入日志。"""

    identity: CommandIdentity
    workdir: str
    timeout: int
    command: str = field(repr=False)
    envs: dict[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        if self.identity.kind != "session" or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.identity.command_id):
            raise ValueError("持久命令标识非法")
        if not self.command or "\x00" in self.command or len(self.command.encode()) > 4 * 1024 * 1024 or not 1 <= self.timeout <= 3600:
            raise ValueError("持久命令参数无效")
        if not isinstance(self.envs, dict) or any(
            not key or "=" in key or "\x00" in key or not isinstance(value, str) or "\x00" in value for key, value in self.envs.items()
        ):
            raise ValueError("持久命令环境无效")


@dataclass(frozen=True, slots=True)
class Operation:
    """只在 Runner 内存中构造的同步操作。其参数、环境和输出不写入执行表。"""

    identity: CommandIdentity
    argv: list[str] = field(repr=False)
    cwd: str
    timeout: int
    output_budget: int
    envs: dict[str, str] = field(default_factory=dict, repr=False)
    authorize: Callable[[], str] | None = field(default=None, repr=False)
    network: Literal["none", "bridge", "default"] = "none"
    request_key: str | None = None
    mount: str | None = None

    def __post_init__(self) -> None:
        if self.identity.kind != "request" or not re.fullmatch(r"[0-9a-f]{32}", self.identity.command_id):
            raise ValueError("一次性命令标识非法")
        if not self.argv or not self.argv[0] or any(not isinstance(arg, str) or "\0" in arg for arg in self.argv):
            raise ValueError("一次性命令参数非法")
        if sum(len(arg.encode()) + 1 for arg in self.argv) > 96 * 1024:
            raise ValueError("一次性命令参数超出大小限制")
        if type(self.timeout) is not int or not 1 <= self.timeout <= 3600:
            raise ValueError("timeout 必须在 1 到 3600 之间")
        if type(self.output_budget) is not int or self.output_budget <= 0:
            raise ValueError("输出限额必须为正整数")


@dataclass(frozen=True, slots=True)
class ProcessProbeResult:
    """来宾探针确认的进程事实，以及宿主是否仍要清理资源。"""

    status: Literal["running", "exited", "timed_out", "cancelled", "unknown"]
    exit_code: int | None = None
    cleanup_pending: bool = False


def guest_run_command(ref: str, *, argv: list[str], timeout: int, new_posix_session: bool = False) -> list[str]:
    """保留 argv 边界。Cube 同步操作独占 POSIX 会话，以便回收另建进程组的子进程。"""
    return [*_GUEST_ARGV, ref, "run-session" if new_posix_session else "run", str(timeout), *argv]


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
