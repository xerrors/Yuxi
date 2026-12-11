"""只服务 sandbox_commands 的来宾程序，不参与模型命令。

宿主把本文件整份作为 python3 -c 的源码送入 VM。模型命令使用 managed_process_guest.py。
argv 第一项是 wrap 或 cancel；wrap 其后的参数是被监管的子进程。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple


class _Process(NamedTuple):
    """内核进程身份和所属会话。"""

    pid: int
    session: int
    started: int


def main() -> None:
    """按 argv 选择包装进程组，或取消已登记的内部操作。"""
    action = sys.argv[1]
    del sys.argv[1]
    if action == "wrap":
        wrap()
    elif action == "cancel":
        cancel()
    else:
        raise SystemExit("未知的内部来宾动作")


def wrap() -> None:
    """创建独立会话，执行随后的参数，并在退出前收回会话内的后代。"""
    os.setsid()
    if Path("/tmp/.yuxi-cancel-" + os.environ["YUXI_EXECUTION_ID"]).exists():
        sys.exit(143)
    process = subprocess.Popen(sys.argv[1:])
    code = process.wait()
    own = os.getpid()

    def followers() -> list[_Process]:
        """本进程作为会话首进程存活期间，其会话编号不会复用。"""
        return [process for process in _processes() if process.session == own and process.pid != own]

    _terminate(followers)
    sys.exit(code if code >= 0 else 128 - code)


def cancel() -> None:
    """用执行标识确认本次会话，再收回会话成员。"""
    # start 的 PID 只有在 wrapper 完成 setsid 后才是会话编号。tombstone 拦截更晚的启动。
    pgid_text = os.environ["YUXI_PGID"]
    expected_session = int(pgid_text) if pgid_text else None
    marker = ("YUXI_EXECUTION_ID=" + os.environ["YUXI_EXECUTION"]).encode()
    tombstone = "/tmp/.yuxi-cancel-" + os.environ["YUXI_EXECUTION"]
    fd = os.open(tombstone, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    os.close(fd)
    verified: set[_Process] = set()
    session = expected_session

    def members() -> list[_Process]:
        """用留存成员和内核启动时间连续验证会话，避免把复用编号认作原会话。"""
        nonlocal session, verified
        processes = list(_processes())
        if session is None:
            for process in processes:
                if process.pid == process.session and _owns_execution(process, marker, require_wrapper=True):
                    session = process.session
                    break
            else:
                return []
        active = [process for process in processes if process.session == session]
        if active and not verified.intersection(active) and not any(_owns_execution(process, marker) for process in active):
            raise RuntimeError("无法确认原命令会话")
        if active:
            verified = set(active)
        return active

    _terminate(members)
    if os.environ["YUXI_TERMINAL"] == "1" or verified or (expected_session is not None and _read_process(expected_session) is None):
        Path(tombstone).unlink(missing_ok=True)


def _terminate(members: Callable[[], list[_Process]]) -> None:
    """先请求退出，再强停并重新确认会话成员。"""
    for sig, delay in ((signal.SIGTERM, 0.3), (signal.SIGKILL, 0.1)):
        active = members()
        if not active:
            return
        for process in active:
            try:
                fd = os.pidfd_open(process.pid)
                try:
                    if _read_process(process.pid) == process:
                        signal.pidfd_send_signal(fd, sig)
                finally:
                    os.close(fd)
            except ProcessLookupError:
                pass
        time.sleep(delay)
    if members():
        raise RuntimeError("目标命令会话未终止")


def _processes() -> Iterator[_Process]:
    """遍历来宾中的存活进程。"""
    for path in Path("/proc").iterdir():
        if path.name.isdigit() and (process := _read_process(int(path.name))) is not None:
            yield process


def _read_process(pid: int) -> _Process | None:
    """一次读取 PID 的状态、会话编号和启动时间。"""
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        if fields[0] not in (b"Z", b"X"):
            return _Process(pid, int(fields[3]), int(fields[19]))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        pass
    return None


def _owns_execution(process: _Process, marker: bytes, *, require_wrapper: bool = False) -> bool:
    """确认持久命令标识；无启动回执时只接受已进入新会话的 wrapper。"""
    path = Path(f"/proc/{process.pid}")
    try:
        if require_wrapper:
            argv = (path / "cmdline").read_bytes().split(b"\0")
            if argv[1:2] != [b"-c"] or argv[3:4] != [b"wrap"]:
                return False
        return marker in (path / "environ").read_bytes().split(b"\0") and _read_process(process.pid) == process
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


if __name__ == "__main__":
    main()
