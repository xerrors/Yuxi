"""两种沙盒共用的命令进程组、退出回执与停止协议。"""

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


@dataclass(frozen=True, slots=True)
class CommandExecution:
    """后端探针确认的状态及是否仍需要处理资源。"""

    status: Literal["running", "exited", "timed_out", "cancelled", "unknown"]
    exit_code: int | None = None
    cleanup_pending: bool = False


def guest_run_command(request: CommandRequest, ref: str) -> list[str]:
    """构造受隔离的 Python supervisor 启动命令。"""
    return [*_GUEST_ARGV, ref, "run", str(request.timeout), request.command]


def guest_probe_command(ref: str, mode: str, pgid: int | None = None) -> list[str]:
    """构造探针命令，已知原组号时要求来宾核对。"""
    command = [*_GUEST_ARGV, ref, mode]
    if pgid:
        command.append(str(pgid))
    return command


def parse_command_probe(output: bytes) -> CommandExecution:
    """只有符合来宾探针协议的结果可以作为退出事实。"""
    text = output.decode("utf-8")
    try:
        status, exit_code = json.loads(text)
    except (TypeError, ValueError):
        raise RuntimeError("命令状态回执无效") from None
    if status == "exited" and type(exit_code) is int and 0 <= exit_code <= 255:
        return CommandExecution("exited", exit_code)
    if status in ("running", "timed_out", "cancelled", "unknown") and exit_code is None:
        return CommandExecution(status)
    raise RuntimeError("命令状态回执无效")


def confirm_command_exit(result: CommandExecution, supervisor_exit_code: int | None) -> CommandExecution:
    """将独立执行流的退出码与来宾回执交叉核对。"""
    if supervisor_exit_code is None:
        return result
    expected = result.exit_code if result.status == "exited" else None
    if result.status in ("cancelled", "timed_out"):
        expected = 0
    if expected is not None and supervisor_exit_code != expected:
        return CommandExecution("unknown", cleanup_pending=result.cleanup_pending)
    return result
