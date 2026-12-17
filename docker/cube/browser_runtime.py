"""个人沙盒浏览器的显示、授权请求和 Chromium 生命周期。"""

import fcntl
import json
import os
import pwd
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

# -I 不加入当前工作目录，只从镜像内加载脚本和 Chromium。
sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_abridge as bridge
from browser_display import ViewError, start_display

RUNTIME_READY = "runtime.ready"
MAX_RESPONSE = 4096
MAX_MESSAGE = 8192


def browser_ready(home: Path) -> bool:
    """仅监听私有请求的宿主持有就绪锁，异常退出遗留的文件不会误报。"""
    try:
        with (home / RUNTIME_READY).open("rb") as marker:
            fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def browser_home() -> Path:
    """仅使用专用系统账号的私有 home，忽略可注入的 HOME。"""
    account = pwd.getpwnam("yuxi-browser")
    home = Path(account.pw_dir)
    info = home.lstat()
    if os.geteuid() != account.pw_uid or not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o077:
        raise ViewError("private account required")
    return home


def json_bytes(value: dict) -> bytes:
    """输出一条限长 JSON，不附带内部异常或诊断信息。"""
    data = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
    if len(data) > MAX_RESPONSE:
        raise ViewError("response too large")
    return data


def call(home, message, timeout):
    """专用账号的私有请求通道，交接数据不进入命令行或日志。"""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(home / "runtime.sock"))
        sock.sendall(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        with sock.makefile("rb") as reader:
            return json.loads(reader.readline(MAX_MESSAGE + 1))


class Browser:
    """按首次请求启动 Chromium，扩展来源只跟随本次成功启动的上下文。"""

    def __init__(self, home, display, chromium):
        self.home = home
        self.display = display
        self.chromium = chromium
        self.context = None
        self.origin = None

    def close(self):
        """先撤销观看，再关闭使用同一 Profile 的上下文。"""
        if self.context:
            self.display.stop_viewer()
            self.context.close()
            self.context = self.origin = None

    def launch(self, origin=None):
        """普通观看允许独立于 aBridge 启动，授权时必须加载指定来源的扩展。"""
        if origin:
            args = bridge.extension_args(self.home, origin)
        else:
            try:
                origin = bridge.bound_origin(self.home)
                args = bridge.extension_args(self.home, origin) if origin else []
            except (ImportError, OSError, ValueError, KeyError):
                origin, args = None, []
        self.close()
        self.context = self.chromium.launch_persistent_context(
            self.home / "profile",
            channel="chromium",
            headless=False,
            no_viewport=True,
            chromium_sandbox=True,
            env=dict(os.environ, **self.display.environment),
            timeout=15000,
            args=["--start-maximized", "--restore-last-session", *args],
            ignore_default_args=["--disable-extensions"] if args else None,
        )
        self.origin = origin

    def dispatch(self, message):
        """在实际启动和激活前再次校验交接，不能用持久绑定推断扩展已加载。"""
        action = message.get("action")
        if action == "viewer":
            key = bytes.fromhex(message["key"])
            if len(key) != 32:
                raise ValueError
            if not self.context:
                self.launch()
            self.display.ensure_viewer(key)
            return {"status": "ready"}
        if action == "binding":
            return bridge.adapter().describe(self.home, self.context if self.origin else None)
        if action == "authorize":
            handoff = message["handoff"]
            origin = bridge.validate_handoff(self.home, handoff)
            if self.origin != origin:
                self.launch(origin)
            return bridge.adapter().activate(self.context, self.home, handoff)
        raise ValueError


def serve(home: Path) -> None:
    """独占 Profile，收到第一个启动请求后再选择扩展并打开 Chromium。"""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    with (home / "profile.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(start_display(home)) as display, sync_playwright() as playwright:
            browser = Browser(home, display, playwright.chromium)
            deadline = time.monotonic() + 30

            def handle(connection):
                """读取一次限长请求并回写结果。"""
                connection.settimeout(2)
                with connection.makefile("rb") as reader:
                    raw = reader.readline(MAX_MESSAGE + 1)
                if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
                    raise ValueError
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError
                connection.sendall(json_bytes(browser.dispatch(message)))

            def finished():
                """Chromium 退出即结束宿主；尚未启动时只等首个请求。"""
                if not browser.context:
                    return time.monotonic() >= deadline
                try:
                    browser.context.wait_for_event("close", timeout=100)
                    return True
                except PlaywrightTimeout:
                    return False

            endpoint = home / "runtime.sock"
            try:
                endpoint.unlink(missing_ok=True)
                with socket.socket(socket.AF_UNIX) as listener, (home / RUNTIME_READY).open("a") as ready:
                    listener.bind(str(endpoint))
                    listener.listen(4)
                    listener.settimeout(0.2)
                    fcntl.flock(ready, fcntl.LOCK_EX)
                    while display.running():
                        try:
                            connection, _ = listener.accept()
                        except TimeoutError:
                            if finished():
                                break
                            continue
                        with connection:
                            try:
                                handle(connection)
                            except Exception:
                                # 浏览器不可用时结束宿主，让下一次请求重新拉起；其余失败只结束本次连接。
                                if not browser.context or not browser.context.browser.is_connected():
                                    break
                                continue
            finally:
                endpoint.unlink(missing_ok=True)
                browser.close()


def start(home: Path) -> None:
    """并发启动由 Profile 锁收敛，仅在实际就绪后返回。"""
    if browser_ready(home):
        return
    process = subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).resolve()), "serve"],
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
    deadline = time.monotonic() + 25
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
    """只允许显式启动观看或交接设备时拉起宿主，查询绑定不会唤醒浏览器。"""
    os.umask(0o077)
    try:
        home = browser_home()
        if sys.argv[1:] == ["serve"]:
            serve(home)
            return 0
        if sys.argv[1:] == ["binding"]:
            result = call(home, {"action": "binding"}, 6) if browser_ready(home) else bridge.adapter().describe(home)
        elif sys.argv[1:] == ["authorize"]:
            raw = sys.stdin.buffer.readline(MAX_MESSAGE + 1)
            if len(raw) > MAX_MESSAGE:
                raise ValueError
            handoff = json.loads(raw)
            bridge.validate_handoff(home, handoff)
            start(home)
            result = call(home, {"action": "authorize", "handoff": handoff}, 85)
        elif sys.argv[1:] == ["start"]:
            key = sys.stdin.buffer.read(33)
            if len(key) != 32:
                raise ValueError
            start(home)
            result = call(home, {"action": "viewer", "key": key.hex()}, 35)
            if result != {"status": "ready"}:
                raise ViewError("viewer unavailable")
        else:
            raise ViewError("invalid command")
        sys.stdout.buffer.write(json_bytes(result))
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
