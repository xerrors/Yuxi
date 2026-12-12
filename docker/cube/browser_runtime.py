"""Cube 中 Chromium 的单进程入口。可选 aBridge 适配器共用同一 Profile。"""

import asyncio
import contextlib
import fcntl
import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

# -I 禁止从当前目录加载模块。只加入镜像提供的固定安装目录。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.sync_api import Error, sync_playwright

from browser_view import MAX_REQUEST, RUNTIME_READY, ViewError, json_bytes, managed_home, start_display, unix_json

ADAPTER = Path("/opt/yuxi-managed-browser/adapter.py")
RUNTIME_SOCKET = "runtime.sock"
BROWSER_BINARIES = Path(__file__).resolve().parent / "chromium"


class BrowserRuntime:
    """拥有 Profile、显示进程和一个活动 Chromium context。"""

    def __init__(self, home, playwright):
        """初始化本地状态。可选扩展只在已有配置或显式登记时加载。"""
        self.home = home
        self.ready_file = home / RUNTIME_READY
        self.playwright = playwright
        self.context = None
        self.origin = None
        self.adapter = runpy.run_path(str(ADAPTER)) if ADAPTER.is_file() else None

    def start(self):
        """启动独立的 Chromium，现有 aBridge 绑定可离线加载扩展。"""
        if self.ready():
            return
        origin = None
        if self.adapter:
            with suppress(OSError, TypeError, ValueError, KeyError):
                # aBridge 登记文件损坏时仍可启动普通 Chromium。
                previous = self.adapter["binding_for"](self.home)
                if previous:
                    origin = self.adapter["valid_origin"](previous["browser_origin"], allow_http=True)
        try:
            self.launch(origin)
        except (OSError, ValueError, Error):
            if origin is None:
                raise
            self.launch(None)

    def launch(self, origin):
        """只能在这个 supervisor 内切换扩展配置，沿用原 Profile。"""
        self.ready_file.unlink(missing_ok=True)
        if self.context:
            self.context.close()
            self.context = None
        arguments = ["--start-maximized", "--restore-last-session"]
        if origin:
            extension = self.adapter["prepare_extension"](self.home, origin)
            arguments.extend([f"--disable-extensions-except={extension}", f"--load-extension={extension}"])
        self.context = self.playwright.chromium.launch_persistent_context(
            self.home / "profile",
            channel="chromium",
            headless=False,
            no_viewport=True,
            chromium_sandbox=True,
            env=dict(os.environ),
            timeout=12000,
            args=arguments,
        )
        self.origin = origin
        self.ready_file.touch()

    def ready(self):
        """只有仍可访问的 Chromium context 才对外报告 ready。"""
        if self.context:
            try:
                self.context.cookies("https://example.invalid/")
                return True
            except Error:
                self.context = None
                self.ready_file.unlink(missing_ok=True)
        return False

    def request(self, message: dict):
        """本地启动和状态独立于插件。可选登记只执行同一个 context。"""
        action = message.get("action")
        if action == "start":
            self.start()
            return {"status": "ready"}
        if not self.adapter:
            return {"status": "failed"}
        if action == "bridge_stop":
            self.ready_file.unlink(missing_ok=True)
            if self.context:
                self.context.close()
                self.context = None
            return self.adapter["describe"](self.home)
        if action == "bridge_status":
            return self.adapter["describe"](self.home, self.context if self.ready() and self.origin else None)
        if action != "bridge_start":
            return {"status": "failed"}
        handoff = message["handoff"]
        binding = self.adapter["platform_binding"](handoff)
        previous = self.adapter["binding_for"](self.home)
        if previous and (
            any(previous[key] != binding[key] for key in ("browser_origin", "device_id"))
            or previous["revision"] > binding["revision"]
        ):
            raise ValueError("binding version or origin changed")
        if not self.ready() or self.origin != binding["browser_origin"]:
            self.launch(binding["browser_origin"])
        self.adapter["activate"](
            self.playwright, self.home, binding, context=self.context, token=handoff.get("bootstrap_token")
        )
        return self.adapter["describe"](self.home, self.context)


@contextlib.contextmanager
def profile_lock(home: Path):
    """独占浏览器资料，兼容旧 aBridge 客户端持有的锁。"""
    with (home / "profile.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def published_ready(home: Path) -> bool:
    """本地状态不等待 aBridge 绑定。上次进程异常退出时忽略残留就绪文件。"""
    try:
        with profile_lock(home):
            return False
    except BlockingIOError:
        return (home / RUNTIME_READY).is_file()


def serve(home: Path) -> None:
    """以与旧客户端相同的 Profile 锁持有唯一 Chromium 和私有入口。"""
    with profile_lock(home), sync_playwright() as playwright:
        (home / RUNTIME_READY).unlink(missing_ok=True)
        runtime = BrowserRuntime(home, playwright)
        display = start_display(home)
        endpoint = home / RUNTIME_SOCKET
        try:
            endpoint.unlink(missing_ok=True)
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(endpoint))
                listener.listen(4)
                listener.settimeout(1)
                while all(child.poll() is None for child in display.children):
                    try:
                        client, _ = listener.accept()
                    except TimeoutError:
                        if runtime.context is not None and not runtime.ready():
                            return
                        continue
                    with client, client.makefile("rb") as stream:
                        client.settimeout(2)
                        action = None
                        had_context = runtime.context is not None
                        try:
                            raw = stream.readline(MAX_REQUEST + 1)
                            if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                                raise ViewError("invalid request")
                            message = json.loads(raw)
                            if not isinstance(message, dict):
                                raise ViewError("invalid request")
                            action = message.get("action")
                            reply = runtime.request(message)
                        except (Error, OSError, ValueError, KeyError, TypeError, ViewError):
                            reply = {"status": "failed"}
                        with suppress(OSError):
                            client.sendall(json_bytes(reply))
                        if action == "bridge_stop" and reply.get("status") != "failed":
                            return
                        if (had_context or action in {"start", "bridge_start"}) and runtime.context is None:
                            return
        finally:
            runtime.ready_file.unlink(missing_ok=True)
            endpoint.unlink(missing_ok=True)
            try:
                if runtime.context:
                    with suppress(Error):
                        runtime.context.close()
            finally:
                display.close()


async def request(home: Path, action: str, data: dict | None = None) -> dict:
    """只有启动可创建 supervisor，启动竞争由同一 Profile 锁收敛。"""
    if action in {"start", "status"} and published_ready(home):
        return {"status": "ready"}
    if action == "status":
        return {"status": "not_connected"}
    message = {"action": action}
    if data is not None:
        message["handoff"] = data
    endpoint = home / RUNTIME_SOCKET
    try:
        return await asyncio.wait_for(unix_json(endpoint, message), 38)
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
        if action in {"bridge_status", "bridge_stop"}:
            if ADAPTER.is_file():
                with profile_lock(home):
                    return runpy.run_path(str(ADAPTER))["describe"](home)
            return {"status": "failed"}
        if action not in {"start", "bridge_start"}:
            raise
    process = subprocess.Popen(
        [sys.executable, "-I", __file__, "serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 23
    while time.monotonic() < deadline:
        try:
            return await asyncio.wait_for(unix_json(endpoint, message), 38)
        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
            # 并发启动时本子进程可能退出，另一启动者仍在准备显示。
            process.poll()
            await asyncio.sleep(0.05)
    raise ViewError("browser runtime did not start")


def main() -> int:
    """固定 CLI 供 Cube 的可信进程入口调用。"""
    os.umask(0o077)
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSER_BINARIES)
    try:
        if len(sys.argv) != 2:
            raise ViewError("invalid command")
        action = sys.argv[1]
        home = managed_home(create=action in {"start", "bridge_start"})
        if action == "serve":
            def stop(*_):
                """先收敛本次 context 和显示进程。"""
                raise SystemExit(0)

            signal.signal(signal.SIGTERM, stop)
            serve(home)
            return 0
        data = None
        if action == "bridge_start":
            raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                raise ViewError("request too large")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ViewError("invalid request")
        reply = asyncio.run(request(home, action, data))
    except FileNotFoundError:
        # 冷 VM 未创建专用账号目录时，接管回执需与在线 describe 的离线形状一致，不能让调用方把缺字段当异常。
        if action in {"bridge_status", "bridge_stop"}:
            reply = {"status": "unbound", "active": False}
        elif action == "status":
            reply = {"status": "not_connected"}
        else:
            reply = {"status": "failed"}
    except (Error, OSError, ValueError, KeyError, TypeError, ViewError):
        reply = {"status": "failed"}
    sys.stdout.buffer.write(json_bytes(reply))
    return 1 if reply.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
