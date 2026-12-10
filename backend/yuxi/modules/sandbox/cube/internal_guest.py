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
from pathlib import Path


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
    """创建独立进程组，执行随后的参数，并在退出前收回同组后代。"""
    os.setsid()
    if Path("/tmp/.yuxi-cancel-" + os.environ["YUXI_EXECUTION_ID"]).exists():
        sys.exit(143)
    # leader 保留执行标识；子命令清空环境也不能脱离所属进程组。
    process = subprocess.Popen(sys.argv[1:])
    code = process.wait()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in _followers():
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        time.sleep(0.1)
    if _followers():
        raise RuntimeError("ordinary child processes remain")
    sys.exit(code if code >= 0 else 128 - code)


def _followers() -> list[int]:
    """同组中除本进程外、尚未成为僵尸的成员。"""
    found = []
    own = os.getpid()
    for path in Path("/proc").iterdir():
        if not path.name.isdigit() or int(path.name) == own:
            continue
        try:
            pid = int(path.name)
            if os.getpgid(pid) != own:
                continue
            state = (path / "stat").read_text().rsplit(")", 1)[1].split()[0]
            if state != "Z":
                found.append(pid)
        except (OSError, ValueError):
            pass
    return found


def cancel() -> None:
    """终止带目标执行标识的进程组。本程序不读取用户 shell 启动配置。"""
    # PID 会复用，不能按 PID 直接终止。tombstone 拦截取消先于启动：pgid 来自 start 事件、
    # 扫描到带执行标识的进程或取得真实 end，都证明 wrapper 已启动。进程组确认终止后不存在
    # 更晚的启动可拦截，此时移除 tombstone；无法证明启动时保留。
    pgid_text = os.environ["YUXI_PGID"]
    pgid = int(pgid_text) if pgid_text else None
    marker = ("YUXI_EXECUTION_ID=" + os.environ["YUXI_EXECUTION"]).encode()
    matched = False
    tombstone = "/tmp/.yuxi-cancel-" + os.environ["YUXI_EXECUTION"]
    fd = os.open(tombstone, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    os.close(fd)
    verified_groups: set[int] = set()

    def members() -> list[tuple[int, bool]]:
        nonlocal matched
        groups = verified_groups
        pids = []
        for path in Path("/proc").iterdir():
            if not path.name.isdigit():
                continue
            try:
                pid = int(path.name)
                group = os.getpgid(pid)
                if pgid is not None and group != pgid:
                    continue
                fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
                if fields[0] == "Z":
                    continue
                pids.append((pid, group))
                if marker in (path / "environ").read_bytes().split(b"\0"):
                    matched = True
                    if group == pid or group == pgid:
                        groups.add(group)
                    elif pgid is None:
                        groups.add(pid)
            except (OSError, ValueError):
                continue
        found = []
        for pid, group in pids:
            if group in groups:
                found.append((group, True))
            elif pid in groups:
                found.append((pid, False))
            elif pgid is not None and group == pgid:
                # leader 标识已丢失但组仍有进程，不能把未知归属当成清理成功。
                raise RuntimeError("process group owner cannot be confirmed")
        return found

    for target, is_group in set(members()):
        try:
            (os.killpg if is_group else os.kill)(target, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if members():
        time.sleep(0.3)
        if members():
            for target, is_group in set(members()):
                try:
                    (os.killpg if is_group else os.kill)(target, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.1)
    if members():
        raise SystemExit("目标命令组未终止")
    if os.environ["YUXI_TERMINAL"] == "1" or os.environ["YUXI_PGID"] or matched:
        Path(tombstone).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
