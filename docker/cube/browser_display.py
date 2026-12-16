"""仅为沙盒浏览器创建的私有显示和 VNC 服务。"""

from __future__ import annotations

import contextlib
import fcntl
import os
import secrets
import select
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

from browser_rfb import ViewError

X11_LOCK_DIRECTORY = Path("/tmp")
X11_SOCKET_DIRECTORY = Path("/tmp/.X11-unix")


def free_display_number() -> int:
    """崩溃残留的 Xserver 会占住编号，只选择当前没有任何端点的显示号。"""
    for number in range(99, 160):
        lock = X11_LOCK_DIRECTORY / f".X{number}-lock"
        socket = X11_SOCKET_DIRECTORY / f"X{number}"
        if not lock.exists() and not socket.exists():
            return number
    raise ViewError("display unavailable")


def start_display(home: str | Path) -> Display:
    """启动私有显示栈，失败时仅回收本轮创建的资源。"""
    home = Path(home)
    display = Display(home)
    try:
        display.start()
    except BaseException:
        display.close()
        raise
    return display


class Display:
    """只管理本次启动的显示子进程和临时端点。"""

    def __init__(self, home: Path):
        """保存本次启动资源，不操作浏览器档案。"""
        self.home = home
        self.children = []
        self.viewer = []
        self.lock = None
        self.number = free_display_number()
        self.environment = {"DISPLAY": f":{self.number}", "XAUTHORITY": str(home / "view.xauth")}

    def start(self):
        """通过 Xserver 就绪管道启动无 TCP 的显示及窗口管理器。"""
        self.lock = os.open(self.home / "view.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.lock)
            self.lock = None
            raise ViewError("display already running") from None
        for name in ("view.xauth", "view.rfb", "view.sock"):
            (self.home / name).unlink(missing_ok=True)

        # FamilyWild 避免主机名差异；cookie 只写私有文件，不放命令行或日志。
        fields = [b"", str(self.number).encode(), b"MIT-MAGIC-COOKIE-1", secrets.token_bytes(16)]
        authority = struct.pack("!H", 65535) + b"".join(struct.pack("!H", len(value)) + value for value in fields)
        fd = os.open(
            self.environment["XAUTHORITY"],
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "wb") as output:
            output.write(authority)
        env = dict(os.environ, **self.environment, HOME=str(self.home))
        read_fd, write_fd = os.pipe()
        try:
            self.children.append(
                subprocess.Popen(
                    [
                        "/usr/bin/Xvfb",
                        self.environment["DISPLAY"],
                        "-screen",
                        "0",
                        "1360x900x24",
                        "-nolisten",
                        "tcp",
                        "-auth",
                        self.environment["XAUTHORITY"],
                        "-displayfd",
                        str(write_fd),
                    ],
                    env=env,
                    pass_fds=(write_fd,),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            )
            os.close(write_fd)
            write_fd = -1
            # Xvfb 可能把显示号和换行分成两次写入，单次 read 会拿到不完整的片段。
            deadline = time.monotonic() + 10
            announced = b""
            while not announced.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([read_fd], [], [], remaining)[0]:
                    break
                chunk = os.read(read_fd, 32)
                if not chunk:
                    break
                announced += chunk
            if announced != f"{self.number}\n".encode():
                raise ViewError("display unavailable")
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)

        self.children.append(self.spawn(["/usr/bin/openbox", "--sm-disable"]))

    def spawn(self, command):
        """显示进程只继承浏览器专用账号的环境。"""
        return subprocess.Popen(
            command,
            env=dict(os.environ, **self.environment, HOME=str(self.home)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            umask=0o077,
        )

    def ensure_viewer(self):
        """仅 Viewer 请求启动 VNC。转发进程故障不影响正在使用的 Chromium。"""
        if self.viewer and all(child.poll() is None for child in self.viewer):
            return
        self.stop(self.viewer)
        for name in ("view.rfb", "view.sock"):
            (self.home / name).unlink(missing_ok=True)
        try:
            self.start_viewer()
        except BaseException:
            self.stop(self.viewer)
            raise

    def start_viewer(self):
        """在当前显示上建立本地 VNC 和受控 WebSocket。"""
        for command in (
            [
                "/usr/bin/x11vnc",
                "-norc",
                "-display",
                self.environment["DISPLAY"],
                "-auth",
                self.environment["XAUTHORITY"],
                "-rfbport",
                "0",
                "-unixsock",
                str(self.home / "view.rfb"),
                "-nopw",
                "-forever",
                "-shared",
                "-nosel",
                "-no6",
                "-rfbportv6",
                "0",
                "-rfbversion",
                "3.8",
            ],
            [
                sys.executable,
                "-I",
                str(Path(__file__).with_name("browser_view.py")),
                "serve",
                str(os.getpid()),
            ],
        ):
            self.viewer.append(self.spawn(command))
        deadline = time.monotonic() + 10
        while not all((self.home / name).is_socket() for name in ("view.rfb", "view.sock")):
            if time.monotonic() >= deadline or any(child.poll() is not None for child in self.viewer):
                raise ViewError("viewer unavailable")
            time.sleep(0.05)
        if any(child.poll() is not None for child in self.viewer):
            raise ViewError("viewer unavailable")

    @staticmethod
    def stop(children):
        """按启动的反向顺序回收子进程。"""
        for child in reversed(children):
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        children.clear()

    def close(self):
        """先关闭观看通道，再结束显示。"""
        self.stop(self.viewer)
        self.stop(self.children)
        if self.lock is not None:
            for name in ("view.xauth", "view.rfb", "view.sock"):
                (self.home / name).unlink(missing_ok=True)
            os.close(self.lock)
            self.lock = None
