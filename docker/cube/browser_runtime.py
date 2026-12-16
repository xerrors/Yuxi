"""个人沙盒浏览器的启动、只读状态查询和进程回收。"""

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

# -I 不加入当前工作目录，只从镜像内加载脚本和 Chromium。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_display import start_display
from browser_view import RUNTIME_READY, ViewError, browser_home, browser_ready, json_bytes


def call(home, message, timeout):
    """专用账号的私有请求通道，交接数据不进入命令行或日志。"""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(home / "runtime.sock"))
        sock.sendall(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        with sock.makefile("rb") as reader:
            return json.loads(reader.readline(8193))


def dispatch(connection, display, context, home, on_request):
    """观看只连接显示，授权只访问已加载的扩展。"""
    connection.settimeout(2)
    with connection.makefile("rb") as reader:
        raw = reader.readline(8193)
    if len(raw) > 8192 or not raw.endswith(b"\n"):
        raise ValueError("invalid request")
    message = json.loads(raw)
    if message == {"action": "viewer"}:
        display.ensure_viewer()
        result = {"status": "ready"}
    elif on_request:
        result = on_request(message, context, home)
    else:
        raise ViewError("extension unavailable")
    connection.sendall(json_bytes(result))


def serve(home: Path, *, args=(), on_request=None, ignore_default_args=None) -> None:
    """监督一个持久 Profile 与私有显示，退出时先撤销就绪标记。"""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    def stop(*_):
        """让正常清理路径收回浏览器和显示进程。"""
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    with (home / "profile.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(start_display(home)) as display, sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                home / "profile",
                channel="chromium",
                headless=False,
                no_viewport=True,
                chromium_sandbox=True,
                env=dict(os.environ, **display.environment),
                timeout=15000,
                args=["--start-maximized", "--restore-last-session", *args],
                ignore_default_args=ignore_default_args,
            )
            endpoint = home / "runtime.sock"
            try:
                endpoint.unlink(missing_ok=True)
                with socket.socket(socket.AF_UNIX) as listener, (home / RUNTIME_READY).open("a") as ready:
                    listener.bind(str(endpoint))
                    listener.listen(4)
                    listener.settimeout(0.2)
                    fcntl.flock(ready, fcntl.LOCK_EX)
                    while all(child.poll() is None for child in display.children):
                        try:
                            connection, _ = listener.accept()
                        except TimeoutError:
                            try:
                                context.wait_for_event("close", timeout=100)
                                break
                            except PlaywrightTimeout:
                                continue
                        with connection:
                            try:
                                dispatch(connection, display, context, home, on_request)
                            except Exception:
                                # 单次授权或观看失败不影响浏览器和另一条通道。
                                continue
            finally:
                endpoint.unlink(missing_ok=True)
                context.close()


def start(home: Path) -> None:
    """并发启动由 Profile 锁收敛，仅在实际就绪后返回。"""
    if browser_ready(home):
        return
    process = subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).with_name("browser_host.py"))],
        env={
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "PLAYWRIGHT_BROWSERS_PATH": str(Path(__file__).resolve().parent / "chromium"),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if browser_ready(home):
            return
        if process.poll() is not None:
            # 与其它启动者竞争失败时，继续等待实际持有 Profile 的进程。
            with (home / "profile.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    break
        time.sleep(0.1)
    raise ViewError("browser unavailable")


def main() -> int:
    """Runner 只使用 start/status，状态查询从不创建或唤醒浏览器。"""
    os.umask(0o077)
    try:
        home = browser_home()
        if sys.argv[1:] == ["start"]:
            start(home)
            if call(home, {"action": "viewer"}, 15) != {"status": "ready"}:
                raise ViewError("viewer unavailable")
        elif sys.argv[1:] != ["status"]:
            raise ViewError("invalid command")
        status = "ready" if browser_ready(home) else "stopped"
    except (KeyError, OSError, ValueError, ViewError):
        status = "failed"
    sys.stdout.buffer.write(json_bytes({"status": status}))
    return int(status == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
