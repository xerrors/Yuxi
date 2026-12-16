"""个人沙盒浏览器的启动、只读状态查询和进程回收。"""

import fcntl
import os
import signal
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

# -I 不加入当前工作目录，只从镜像内加载脚本和 Chromium。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_display import start_display
from browser_view import RUNTIME_READY, ViewError, browser_home, browser_ready, json_bytes


def serve(home: Path) -> None:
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
                args=["--start-maximized", "--restore-last-session"],
            )
            try:
                with (home / RUNTIME_READY).open("a") as ready:
                    fcntl.flock(ready, fcntl.LOCK_EX)
                    while all(child.poll() is None for child in display.children):
                        try:
                            context.wait_for_event("close", timeout=1000)
                            break
                        except PlaywrightTimeout:
                            continue
            finally:
                context.close()


def start(home: Path) -> None:
    """并发启动由 Profile 锁收敛，仅在实际就绪后返回。"""
    if browser_ready(home):
        return
    process = subprocess.Popen(
        [sys.executable, "-I", __file__, "serve"],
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
        if sys.argv[1:] == ["serve"]:
            serve(home)
            return 0
        if sys.argv[1:] == ["start"]:
            start(home)
        elif sys.argv[1:] != ["status"]:
            raise ViewError("invalid command")
        status = "ready" if browser_ready(home) else "stopped"
    except (KeyError, OSError, ViewError):
        status = "failed"
    sys.stdout.buffer.write(json_bytes({"status": status}))
    return int(status == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
