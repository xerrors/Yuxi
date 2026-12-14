"""在 Linux 来宾中运行命令进程组，并复核停止与退出。

此文件不在宿主导入。managed_process.py 整份读入，由容器或 VM 以 python3 -I -c 执行。
状态写在 /tmp/.yuxi-command-<ref>。stdout 回执仍是 [status, exit_code]。
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

# 宿主按相同协议前缀传递命令环境，来宾源码只依赖标准库。
GUEST_ENV_PREFIX = "YUXI_COMMAND_ENV_"
_MARKER_KEY = "YUXI_EXECUTION_ID"
_STATE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
_STOP_ACTIONS = ("cancelled", "unknown", "force")


class _Leader(NamedTuple):
    """记录进程组身份，独占 POSIX 会话时额外记录回收范围。"""

    pid: int
    started: str
    posix_session: bool = False


class _Stop(NamedTuple):
    """已发布的停止意图。磁盘上仍是 [reason, at]。"""

    reason: str
    at: float


class _Receipt(NamedTuple):
    """来宾确认的进程事实。stdout 和结果文件仍是 [status, exit_code]。"""

    status: str
    exit_code: int | None


def main() -> int:
    """打开命令状态目录，分派启动或控制请求。"""
    ref, action, *args = sys.argv[1:]
    path = f"/tmp/.yuxi-command-{ref}"
    launch = action in ("run", "run-session")
    creates_state = launch or action in _STOP_ACTIONS
    if creates_state:
        with suppress(FileExistsError):
            os.mkdir(path, 0o700)
    try:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if creates_state:
            raise
        print(json.dumps(_Receipt("running", None)))
        return 0

    try:
        if launch:
            timeout, *argv = args
            return _run(directory, ref, int(timeout), argv, posix_session=action == "run-session")
        expected = int(args[0]) if args else None
        print(json.dumps(_probe(directory, path, ref, action, expected)))
        return 0
    finally:
        os.close(directory)


def _run(directory: int, ref: str, timeout: int, argv: list[str], *, posix_session: bool) -> int:
    """独占启动许可，等待命令退出或停止，再确认组内没有存活后代。"""
    pid = os.getpid()
    if posix_session:
        os.setsid()
    elif os.getpgrp() != pid:
        os.setpgid(0, 0)
    leader = _Leader(pid, _birth(pid), posix_session)
    if not _write_state(directory, "leader", leader if posix_session else leader[:2]):
        raise RuntimeError("command was already started")
    if stop := _read_stop(directory):
        _write_state(directory, "result", _Receipt(stop.reason, None))
        return 0

    env = {key: value for key, value in os.environ.items() if not key.startswith(GUEST_ENV_PREFIX)}
    env.update((key[len(GUEST_ENV_PREFIX) :], value) for key, value in os.environ.items() if key.startswith(GUEST_ENV_PREFIX))
    env[_MARKER_KEY] = ref
    process = subprocess.Popen(argv, env=env)
    deadline = time.monotonic() + timeout
    reason = "timed_out"
    while (code := process.poll()) is None:
        if (stop := _read_stop(directory)) is not None and stop.at <= deadline:
            reason = stop.reason
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    receipt = _Receipt(reason, None) if code is None else _Receipt("exited", code if code >= 0 else 128 - code)

    # supervisor 在整个收尾阶段仍占据组号，阻止 PID 复用影响其他命令。
    _terminate_followers(directory, leader)
    if any(member != pid for member in _group_members(pid, posix_session=posix_session)):
        raise RuntimeError("command group still active")

    _write_state(directory, "result", receipt)
    return receipt.exit_code if receipt.status == "exited" else 0


def _probe(directory: int, path: str, ref: str, action: str, expected: int | None) -> _Receipt:
    """记录停止意图，必要时强停，核实原组后再读取或清除回执。"""
    leader = _read_leader(directory, expected)
    # 强制停止补写可能未送达的软停止标记，拦截迟到启动并保留已有停止原因。
    if action in _STOP_ACTIONS and _read_receipt(directory) is None:
        reason = "unknown" if action == "force" else action
        _write_state(directory, "stop", _Stop(reason, time.monotonic()))
        if leader is None:
            leader = _read_leader(directory, expected)
    if leader is None and expected is not None and _group_members(expected):
        return _Receipt("running", None)
    if action == "force" and leader is not None and _read_receipt(directory) is None:
        _force(directory, ref, leader)

    receipt = _read_receipt(directory)
    if leader is not None:
        if _original_members(leader):
            return _Receipt("running", None)
        if receipt is None:
            receipt = _Receipt("unknown", None)
        if action == "purge":
            for name in ("leader", "result", "stop"):
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=directory)
            os.rmdir(path)
    elif receipt is None:
        # 未确认启动时保留停止标记，迟到的 supervisor 仍需读取它。
        stop = _read_stop(directory)
        receipt = _Receipt(stop.reason if stop is not None else "running", None)
    return receipt


def _read_leader(directory: int, expected: int | None) -> _Leader | None:
    """只允许操作启动帧确认的原进程组。"""
    raw = _read_state(directory, "leader")
    leader = None if raw is None else _Leader(*raw)
    if expected is not None and leader is not None and leader.pid != expected:
        raise RuntimeError("original command group identity changed")
    return leader


def _read_stop(directory: int) -> _Stop | None:
    """读取已发布的停止意图。"""
    raw = _read_state(directory, "stop")
    if raw is None:
        return None
    return _Stop(raw[0], raw[1])


def _read_receipt(directory: int) -> _Receipt | None:
    """读取已发布的进程事实。"""
    raw = _read_state(directory, "result")
    if raw is None:
        return None
    return _Receipt(raw[0], raw[1])


def _force(directory: int, ref: str, leader: _Leader) -> None:
    """暂停 supervisor，先清理组成员再停止 supervisor。"""
    pidfd = None
    suspended = False
    try:
        with suppress(ProcessLookupError):
            pidfd = os.pidfd_open(leader.pid)
            if _is_supervisor(leader, ref):
                signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
                suspended = True
        _terminate_followers(directory, leader, ref=ref)
        if suspended and _read_receipt(directory) is None and all(member == leader.pid for member in _original_members(leader)):
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                # 信号送达和 PID 退出之间存在窗口，待退出后再核对组内存活成员。
                select.select([pidfd], [], [], 0.5)
            suspended = False
    finally:
        if suspended:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGCONT)
        if pidfd is not None:
            os.close(pidfd)


def _terminate_followers(directory: int, leader: _Leader, *, ref: str | None = None) -> None:
    """依次发送 TERM 和 KILL；外部恢复时逐轮核对原组和退出回执。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        members = _group_members(leader.pid, posix_session=leader.posix_session) if ref is None else _original_members(leader)
        followers = [member for member in members if member != leader.pid]
        if not followers or (ref is not None and _read_receipt(directory) is not None):
            break
        for member in followers:
            _signal_follower(member, leader, sig, ref=ref)
        time.sleep(0.15)


def _signal_follower(pid: int, leader: _Leader, sig: signal.Signals, *, ref: str | None = None) -> None:
    """通过 pidfd 定向发信号，原 supervisor 失联时要求后代的继承标识。"""
    with suppress(FileNotFoundError, ProcessLookupError):
        pidfd = os.pidfd_open(pid)
        try:
            if (os.getsid(pid) if leader.posix_session else os.getpgid(pid)) != leader.pid:
                return
            if ref is not None and not _is_supervisor(leader, ref):
                marker = f"{_MARKER_KEY}={ref}".encode()
                try:
                    if marker not in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                        return
                except PermissionError:
                    return
            signal.pidfd_send_signal(pidfd, sig)
        finally:
            os.close(pidfd)


def _is_supervisor(leader: _Leader, ref: str) -> bool:
    """通过启动时间、组号和来宾引导参数确认原进程。"""
    try:
        argv = Path(f"/proc/{leader.pid}/cmdline").read_bytes().split(b"\0")[:-1]
        # python -I -c 源码之后是固定的 ref 和动作，子进程参数数量可变。
        return (
            _birth(leader.pid) == leader.started
            and os.getpgid(leader.pid) == leader.pid
            and argv[1:3] == [b"-I", b"-c"]
            and argv[4:6] == [ref.encode(), b"run-session" if leader.posix_session else b"run"]
        )
    except (FileNotFoundError, ProcessLookupError):
        return False


def _original_members(leader: _Leader) -> list[int]:
    """读取原组存活成员，拒绝已经分配给其他进程的组号。"""
    members = _group_members(leader.pid, posix_session=leader.posix_session)
    try:
        if _birth(leader.pid) != leader.started:
            return []
    except FileNotFoundError:
        # supervisor 已退出但原组仍被成员占用时，内核不会复用组号。
        pass
    return members


def _group_members(group: int, *, posix_session: bool = False) -> list[int]:
    """读取内核记录中仍存活的组成员。"""
    members = []
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            fields = _stat_fields(path)
            if int(fields[3 if posix_session else 2]) == group and fields[0] not in ("Z", "X"):
                members.append(int(path.name))
        except (OSError, ValueError):
            continue
    return members


def _birth(pid: int) -> str:
    """读取内核开始时间，用于识别 PID 复用。"""
    return _stat_fields(Path(f"/proc/{pid}"))[19]


def _stat_fields(path: Path) -> list[str]:
    """取出 /proc/<pid>/stat 中可能含括号的进程名之后的字段。"""
    # 内核按字节截断 comm，进程名可能含不完整的 UTF-8 字符。
    return (path / "stat").read_bytes().rsplit(b")", 1)[1].decode("ascii").split()


def _read_state(directory: int, name: str) -> list | None:
    """读取目录内的有界状态文件。"""
    try:
        fd = os.open(name, os.O_RDONLY | _STATE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        return json.loads(stream.read(256))


def _write_state(directory: int, name: str, value: tuple) -> bool:
    """每种状态只发布一次，保留首次启动、停止和退出的事实。"""
    temporary = f"{name}-{os.getpid()}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _STATE_FLAGS, 0o600, dir_fd=directory)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream)
    try:
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except FileExistsError:
        return False
    finally:
        os.unlink(temporary, dir_fd=directory)
    return True


if __name__ == "__main__":
    sys.exit(main())
