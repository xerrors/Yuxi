"""个人沙盒浏览器的启动、只读状态查询和进程回收。"""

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
from browser_display import ViewError, start_display

RUNTIME_READY = "runtime.ready"
MAX_RESPONSE = 4096


def browser_ready(home: Path) -> bool:
    """仅运行中的 Chromium 持有就绪锁，异常退出遗留的文件不会误报。"""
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
            return json.loads(reader.readline(8193))


def serve(home: Path) -> None:
    """独占 Profile。首次授权才允许重启当前上下文并从固定目录加载扩展。"""
    from browser_abridge import adapter, extension_args
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    with (home / "profile.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(start_display(home)) as display, sync_playwright() as playwright:

            def launch(args):
                return playwright.chromium.launch_persistent_context(
                    home / "profile",
                    channel="chromium",
                    headless=False,
                    no_viewport=True,
                    chromium_sandbox=True,
                    env=dict(os.environ, **display.environment),
                    timeout=15000,
                    args=["--start-maximized", "--restore-last-session", *args],
                    ignore_default_args=["--disable-extensions"] if args else None,
                )

            try:
                args = extension_args(home)
            except (ImportError, OSError, ValueError, KeyError):
                args = []
            context = launch(args)

            def dispatch(message):
                nonlocal context
                if message == {"action": "status"}:
                    return {"status": "ready" if display.viewing() else "stopped"}
                if message.get("action") == "viewer":
                    key = bytes.fromhex(message["key"])
                    if len(key) != 32:
                        raise ValueError
                    display.ensure_viewer(key)
                    return {"status": "ready"}
                client = adapter()
                if message == {"action": "binding"}:
                    return client.describe(home, context if client.binding_for(home) else None)
                if message.get("action") != "start":
                    raise ValueError
                handoff = message["handoff"]
                target = client.validate_handoff(home, handoff)
                if not client.binding_for(home):
                    if not handoff.get("bootstrap_token"):
                        raise ValueError
                    extension = extension_args(home, target["browser_origin"])
                    # 重启前结束观看，旧窗口不能自动获得新浏览器的输入权。
                    display.stop(display.viewer)
                    context.close()
                    context = launch(extension)
                return client.activate(context, home, handoff)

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
                                connection.settimeout(2)
                                with connection.makefile("rb") as reader:
                                    raw = reader.readline(8193)
                                if len(raw) > 8192 or not raw.endswith(b"\n"):
                                    raise ValueError
                                message = json.loads(raw)
                                if not isinstance(message, dict):
                                    raise ValueError
                                connection.sendall(json_bytes(dispatch(message)))
                            except Exception:
                                if not context.browser.is_connected():
                                    break
                                continue
            finally:
                endpoint.unlink(missing_ok=True)
                context.close()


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
            key = sys.stdin.buffer.read(33)
            if len(key) != 32:
                raise ValueError
            start(home)
            if call(home, {"action": "viewer", "key": key.hex()}, 15) != {"status": "ready"}:
                raise ViewError("viewer unavailable")
            status = "ready"
        elif sys.argv[1:] == ["status"]:
            status = call(home, {"action": "status"}, 3)["status"] if browser_ready(home) else "stopped"
        else:
            raise ViewError("invalid command")
    except (KeyError, OSError, ValueError, ViewError):
        status = "failed"
    sys.stdout.buffer.write(json_bytes({"status": status}))
    return int(status == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
