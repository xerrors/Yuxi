"""在 Linux 来宾中运行一个 Shell 进程组，并复核停止与退出。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

# 宿主按相同协议前缀传递命令环境，来宾源码只依赖标准库。
GUEST_ENV_PREFIX = "YUXI_COMMAND_ENV_"
_MARKER_KEY = "YUXI_EXECUTION_ID"
_STATE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
_STOP_MODES = ("cancelled", "unknown", "force")


def main() -> int:
    """打开命令状态目录，分派启动或控制请求。"""
    ref, mode, *args = sys.argv[1:]
    path = f"/tmp/.yuxi-command-{ref}"
    creates_state = mode == "run" or mode in _STOP_MODES
    if creates_state:
        with suppress(FileExistsError):
            os.mkdir(path, 0o700)
    try:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if creates_state:
            raise
        print(json.dumps(["running", None]))
        return 0

    try:
        if mode == "run":
            timeout, command = args
            return _run(directory, ref, int(timeout), command)
        expected = int(args[0]) if args else None
        print(json.dumps(_probe(directory, path, ref, mode, expected)))
        return 0
    finally:
        os.close(directory)


def _run(directory: int, ref: str, timeout: int, command: str) -> int:
    """独占启动许可，等待 Shell 退出或停止，再确认组内没有存活后代。"""
    pid = os.getpid()
    if os.getpgrp() != pid:
        os.setpgid(0, 0)
    leader = [pid, _birth(pid)]
    if not _write_state(directory, "leader", leader):
        raise RuntimeError("command was already started")
    if stop := _read_state(directory, "stop"):
        _write_state(directory, "result", [stop[0], None])
        return 0

    env = {key: value for key, value in os.environ.items() if not key.startswith(GUEST_ENV_PREFIX)}
    env.update((key[len(GUEST_ENV_PREFIX) :], value) for key, value in os.environ.items() if key.startswith(GUEST_ENV_PREFIX))
    env[_MARKER_KEY] = ref
    process = subprocess.Popen(["/bin/bash", "-lc", command], env=env)
    deadline = time.monotonic() + timeout
    reason = "timed_out"
    while (code := process.poll()) is None:
        if (stop := _read_state(directory, "stop")) is not None and stop[1] <= deadline:
            reason = stop[0]
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    result = [reason, None] if code is None else ["exited", code if code >= 0 else 128 - code]

    # supervisor 在整个收尾阶段仍占据组号，阻止 PID 复用影响其他命令。
    _terminate_followers(directory, leader)
    if any(member != pid for member in _group_members(pid)):
        raise RuntimeError("command group still active")

    _write_state(directory, "result", result)
    return result[1] if result[0] == "exited" else 0


def _probe(directory: int, path: str, ref: str, mode: str, expected: int | None) -> list:
    """执行停止意图并读取回执，确认原进程组已退出后才返回终态。"""
    leader = _read_leader(directory, expected)
    # 强制停止补写可能未送达的软停止标记，拦截迟到启动并保留已有停止原因。
    if mode in _STOP_MODES and _read_state(directory, "result") is None:
        reason = "unknown" if mode == "force" else mode
        _write_state(directory, "stop", [reason, time.monotonic()])
        if leader is None:
            leader = _read_leader(directory, expected)
    if leader is None and expected is not None and _group_members(expected):
        return ["running", None]
    if mode == "force" and leader is not None and _read_state(directory, "result") is None:
        _force(directory, ref, leader)

    result = _read_state(directory, "result")
    if leader is not None:
        if _original_members(leader):
            return ["running", None]
        if result is None:
            result = ["unknown", None]
        if mode == "purge":
            for name in ("leader", "result", "stop"):
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=directory)
            os.rmdir(path)
    elif result is None:
        # 未确认启动时保留停止标记，迟到的 supervisor 仍需读取它。
        stop = _read_state(directory, "stop")
        result = [stop[0] if stop is not None else "running", None]
    return result


def _read_leader(directory: int, expected: int | None) -> list | None:
    """只允许操作启动帧确认的原进程组。"""
    leader = _read_state(directory, "leader")
    if expected is not None and leader is not None and leader[0] != expected:
        raise RuntimeError("original command group identity changed")
    return leader


def _force(directory: int, ref: str, leader: list) -> None:
    """暂停 supervisor，先清理组成员再停止 supervisor。"""
    pid = leader[0]
    pidfd = None
    suspended = False
    try:
        with suppress(ProcessLookupError):
            pidfd = os.pidfd_open(pid)
            if _is_supervisor(leader, ref):
                signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
                suspended = True
        _terminate_followers(directory, leader, ref=ref)
        if suspended and _read_state(directory, "result") is None and all(member == pid for member in _original_members(leader)):
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            suspended = False
    finally:
        if suspended:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGCONT)
        if pidfd is not None:
            os.close(pidfd)


def _terminate_followers(directory: int, leader: list, *, ref: str | None = None) -> None:
    """依次发送 TERM 和 KILL；外部恢复时逐轮核对原组和退出回执。"""
    pid = leader[0]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        members = _group_members(pid) if ref is None else _original_members(leader)
        followers = [member for member in members if member != pid]
        if not followers or (ref is not None and _read_state(directory, "result") is not None):
            break
        for member in followers:
            _signal_follower(member, leader, sig, ref=ref)
        time.sleep(0.15)


def _signal_follower(pid: int, leader: list, sig: signal.Signals, *, ref: str | None = None) -> None:
    """通过 pidfd 定向发信号，原 supervisor 失联时要求后代的继承标识。"""
    with suppress(FileNotFoundError, ProcessLookupError):
        pidfd = os.pidfd_open(pid)
        try:
            if os.getpgid(pid) != leader[0]:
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


def _is_supervisor(leader: list, ref: str) -> bool:
    """复核启动时间、组号和固定的启动参数尾部。"""
    pid, started = leader
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
        # 最后四项始终是 ref、run、timeout 和 command，兼容 -c 和直接运行文件。
        return _birth(pid) == started and os.getpgid(pid) == pid and argv[-4:-2] == [ref.encode(), b"run"]
    except (FileNotFoundError, ProcessLookupError):
        return False


def _original_members(leader: list) -> list[int]:
    """读取原组存活成员，拒绝已经分配给其他进程的组号。"""
    pid, started = leader
    members = _group_members(pid)
    try:
        if _birth(pid) != started:
            return []
    except FileNotFoundError:
        # supervisor 已退出但原组仍被成员占用时，内核不会复用组号。
        pass
    return members


def _group_members(group: int) -> list[int]:
    """读取内核记录中仍存活的组成员。"""
    members = []
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            fields = _stat_fields(path)
            if int(fields[2]) == group and fields[0] not in ("Z", "X"):
                members.append(int(path.name))
        except (OSError, ValueError):
            continue
    return members


def _birth(pid: int) -> str:
    """读取内核开始时间，用于识别 PID 复用。"""
    return _stat_fields(Path(f"/proc/{pid}"))[19]


def _stat_fields(path: Path) -> list[str]:
    """取出 /proc/<pid>/stat 中可能含括号的进程名之后的字段。"""
    return (path / "stat").read_text().rsplit(")", 1)[1].split()


def _read_state(directory: int, name: str) -> list | None:
    """读取目录内的有界状态文件。"""
    try:
        fd = os.open(name, os.O_RDONLY | _STATE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        return json.loads(stream.read(256))


def _write_state(directory: int, name: str, value: list) -> bool:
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
