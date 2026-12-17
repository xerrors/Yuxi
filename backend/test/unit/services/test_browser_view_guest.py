"""浏览器的长连接握手、窗口替换与冷启动回归。"""

import asyncio
import importlib
import io
import json
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from test.unit.config._shared import project_root
from yuxi.modules.sandbox.cube.browser_viewer import authenticate_viewer

try:
    GUEST = project_root() / "docker/cube"
except pytest.skip.Exception as exc:
    pytest.skip(str(exc), allow_module_level=True)
MODULE = GUEST / "browser_view.py"
# 来宾程序使用 -I，并且只在自身进程中加载同级模块。隔离测试进程的全局搜索路径和模块缓存。
with patch.object(sys, "path", [str(GUEST), *sys.path]), patch.dict(sys.modules):
    view = importlib.import_module("browser_view")
    display = importlib.import_module("browser_display")
    runtime = importlib.import_module("browser_runtime")
    bridge = importlib.import_module("browser_abridge")


@pytest.fixture
def socket_home():
    """Linux Unix socket 路径限长，使用明确的短临时私有目录。"""
    with TemporaryDirectory(prefix="view-", dir="/tmp") as directory:
        home = Path(directory)
        with (home / runtime.RUNTIME_READY).open("w") as ready:
            runtime.fcntl.flock(ready, runtime.fcntl.LOCK_EX)
            yield home


def test_private_home_ignores_home_env_and_rejects_other_account_or_public_directory(monkeypatch, tmp_path):
    """yuxi-browser 身份和目录权限属于执行边界，不能由 HOME 覆盖。"""
    uid = tmp_path.stat().st_uid
    monkeypatch.setattr(runtime.pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(tmp_path), pw_uid=uid))
    monkeypatch.setattr(runtime.os, "geteuid", lambda: uid)
    monkeypatch.setenv("HOME", "/tmp/not-the-browser-home")
    tmp_path.chmod(0o700)
    assert runtime.browser_home() == tmp_path
    tmp_path.chmod(0o755)
    with pytest.raises(display.ViewError, match="private account"):
        runtime.browser_home()
    tmp_path.chmod(0o700)
    monkeypatch.setattr(runtime.os, "geteuid", lambda: uid + 1)
    with pytest.raises(display.ViewError, match="private account"):
        runtime.browser_home()


def test_display_lock_failure_does_not_remove_other_owners_sockets(tmp_path):
    """未取得显示锁的启动失败不得删除仍在用的显示端点。"""
    sentinel = tmp_path / "view.xauth"
    sentinel.write_bytes(b"other display")
    with (tmp_path / "view.lock").open("w") as owner:
        runtime.fcntl.flock(owner, runtime.fcntl.LOCK_EX)
        stack = display.Display(tmp_path)
        with pytest.raises(display.ViewError, match="already running"):
            stack.start()
        stack.close()
        assert sentinel.read_bytes() == b"other display"


def test_display_skips_number_occupied_by_orphaned_xserver(monkeypatch, tmp_path):
    """残留锁文件或套接字不能阻塞下次启动，本次启动必须使用探测到的显示号。"""
    (tmp_path / ".X99-lock").write_text("12345")
    (tmp_path / "X11-unix").mkdir()
    (tmp_path / "X11-unix" / "X100").write_text("")
    monkeypatch.setattr(display, "X11_LOCK_DIRECTORY", tmp_path)
    monkeypatch.setattr(display, "X11_SOCKET_DIRECTORY", tmp_path / "X11-unix")
    recorded = {}

    def unavailable(command, **kwargs):
        """记录真实启动参数与凭据文件，并在产生子进程前失败。"""
        recorded["command"] = command
        recorded["xauth"] = (tmp_path / "view.xauth").read_bytes()
        raise OSError("unavailable")

    monkeypatch.setattr(display.subprocess, "Popen", unavailable)
    with pytest.raises(OSError):
        display.start_display(tmp_path)
    assert recorded["command"][:2] == ["/usr/bin/Xvfb", ":101"]
    assert b"\x00\x03101" in recorded["xauth"]


def test_display_probe_fails_closed_when_every_number_is_occupied(monkeypatch, tmp_path):
    """全部显示号被占用时必须显式失败，不能复用未知归属的显示。"""
    (tmp_path / "X11-unix").mkdir()
    for number in range(99, 160):
        (tmp_path / f".X{number}-lock").write_text("12345")
    monkeypatch.setattr(display, "X11_LOCK_DIRECTORY", tmp_path)
    monkeypatch.setattr(display, "X11_SOCKET_DIRECTORY", tmp_path / "X11-unix")

    with pytest.raises(display.ViewError, match="display unavailable"):
        display.free_display_number()


def test_display_partial_start_failure_restores_environment_and_preserves_profile(monkeypatch, tmp_path):
    """部分启动失败也清理显示私密文件，但不删除 profile 或原 launcher 环境。"""
    (tmp_path / "profile").mkdir()
    profile = tmp_path / "profile" / "state"
    profile.write_bytes(b"profile data")
    monkeypatch.setenv("DISPLAY", ":old")
    monkeypatch.setenv("XAUTHORITY", "/private/previous-auth")

    def unavailable(*args, **kwargs):
        """模拟 Xserver 无法启动，验证真实文件副作用的回收。"""
        raise OSError("unavailable")

    monkeypatch.setattr(display.subprocess, "Popen", unavailable)
    with pytest.raises(OSError, match="unavailable"):
        display.start_display(tmp_path)
    assert runtime.os.environ["DISPLAY"] == ":old"
    assert runtime.os.environ["XAUTHORITY"] == "/private/previous-auth"
    assert not (tmp_path / "view.xauth").exists()
    assert profile.read_bytes() == b"profile data"


@pytest.mark.parametrize("stale_marker", [True, False])
def test_binding_query_neither_starts_a_browser_nor_trusts_a_stale_ready_file(tmp_path, monkeypatch, stale_marker):
    """冷查询不创建文件，进程失联留下的就绪文件也不会被误用。"""
    marker = tmp_path / runtime.RUNTIME_READY
    if stale_marker:
        marker.touch()
    client = MagicMock()
    client.describe.return_value = {"status": "unbound"}
    monkeypatch.setattr(bridge, "adapter", lambda: client)
    output = io.BytesIO()
    monkeypatch.setattr(runtime, "browser_home", lambda: tmp_path)
    monkeypatch.setattr(runtime.os, "umask", lambda _: None)
    monkeypatch.setattr(runtime.sys, "argv", ["browser_runtime.py", "binding"])
    monkeypatch.setattr(runtime.sys, "stdout", SimpleNamespace(buffer=output))
    assert runtime.main() == 0
    assert json.loads(output.getvalue()) == {"status": "unbound"}
    assert list(tmp_path.iterdir()) == ([marker] if stale_marker else [])


def test_start_reuses_existing_browser(socket_home, monkeypatch):
    """已持有就绪锁时，重复启动不会打断当前页面或重新拉起子进程。"""
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected duplicate browser"))
    runtime.start(socket_home)


def test_bound_browser_restores_only_its_own_extension(monkeypatch, tmp_path):
    """已绑定的浏览器从私有资料恢复，不依赖 Viewer 提供服务地址。"""
    origin = "https://bridge.example"
    client = SimpleNamespace(
        binding_for=lambda _: {"browser_origin": origin},
        prepare=lambda home, server, **options: home / "extension" if server == origin else pytest.fail("unexpected origin"),
    )
    monkeypatch.setattr(bridge, "adapter", lambda: client)
    assert bridge.extension_args(tmp_path, bridge.bound_origin(tmp_path)) == [
        f"--disable-extensions-except={tmp_path / 'extension'}",
        f"--load-extension={tmp_path / 'extension'}",
    ]


def test_extension_is_only_loaded_on_authorization_or_bound_start(monkeypatch, tmp_path):
    """首次确认与后续恢复使用同一套启动参数，没有运行时扩展加载。"""
    client = SimpleNamespace(binding_for=lambda _: None, prepare=lambda home, origin, **options: home / "extension")
    monkeypatch.setattr(bridge, "adapter", lambda: client)
    assert bridge.bound_origin(tmp_path) is None
    first = bridge.extension_args(tmp_path, "https://bridge.example")
    client.binding_for = lambda _: {"browser_origin": "https://bridge.example"}
    assert first and first == bridge.extension_args(tmp_path, bridge.bound_origin(tmp_path))


@pytest.mark.parametrize("bound", [False, True])
def test_authorization_loads_extension_on_first_launch_or_after_failed_prepare(tmp_path, monkeypatch, bound):
    """首次冷授权只启动一次，已绑定但准备失败的普通观看可在恢复时重试。"""
    origin = "https://bridge.example"
    binding = {"browser_origin": origin}
    client = MagicMock()
    client.binding_for.return_value = binding if bound else None
    client.validate_handoff.return_value = binding
    client.prepare.side_effect = [OSError(), tmp_path / "extension"] if bound else [tmp_path / "extension"]
    client.activate.return_value = {"status": "running"}
    monkeypatch.setattr(bridge, "adapter", lambda: client)
    chromium = MagicMock()
    display_stack = MagicMock(environment={})
    browser = runtime.Browser(tmp_path, display_stack, chromium)
    if bound:
        browser.dispatch({"action": "viewer", "key": "ab" * 32})
        assert not chromium.launch_persistent_context.call_args.kwargs["ignore_default_args"]
        browser.dispatch({"action": "binding"})
        client.describe.assert_called_with(tmp_path, None)
    handoff = {} if bound else {"bootstrap_token": "fixture"}
    assert browser.dispatch({"action": "authorize", "handoff": handoff}) == {"status": "running"}
    launches = chromium.launch_persistent_context.call_args_list
    assert len(launches) == (2 if bound else 1)
    assert f"--load-extension={tmp_path / 'extension'}" in launches[-1].kwargs["args"]
    assert all(call.args == (tmp_path / "profile",) for call in launches)
    if bound:
        display_stack.stop_viewer.assert_called_once()
    client.activate.assert_called_once_with(chromium.launch_persistent_context.return_value, tmp_path, handoff)


async def test_guest_mode_requires_fresh_proof():
    """真实握手的回执不能用于另一条连接或改写权限。"""
    key = secrets.token_bytes(32)
    modes = []

    async def guest(ws):
        try:
            modes.append(await view.authenticate(ws, key))
        except ValueError:
            await ws.close(1008)

    async with serve(guest, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/view"
        async with connect(url, proxy=None) as ws:
            with patch.object(ws, "send", wraps=ws.send) as sent:
                await authenticate_viewer(ws, key, True)
                nonce, proof = (call.args[0] for call in sent.await_args_list)
            await ws.wait_closed()
        async with connect(url, proxy=None) as ws:
            await ws.send(nonce)
            await ws.recv()
            await ws.send(proof)
            await ws.wait_closed()
            assert ws.close_code == 1008
        async with connect(url, proxy=None) as ws:
            await authenticate_viewer(ws, key, False)
            await ws.wait_closed()
    assert modes == [True, False]


async def test_failed_handshake_keeps_original_and_timeout_releases(monkeypatch):
    """模拟 VNC 字节流，来宾握手、断开和自动回收仍经过真实 WebSocket。"""
    key = secrets.token_bytes(32)
    service = view.Viewer(key)
    spawn = asyncio.create_subprocess_exec
    released = asyncio.Event()

    # 强制 A 释放输入前 B 就已断开，不能让 C 越过仍在清理的 A。
    closing = asyncio.Event()
    resume = asyncio.Event()
    vnc = view.vnc

    @asynccontextmanager
    async def slow_close(writable):
        async with vnc(writable) as stream:
            try:
                yield stream
            finally:
                if writable:
                    closing.set()
                    await asyncio.wait_for(resume.wait(), 2)

    monkeypatch.setattr(view, "vnc", slow_close)

    async def display_process(*args, **kwargs):
        # 就绪只来自显示进程。客户端发来的任意文本都不能替换旧窗口。
        notify = args[args.index("-afteraccept") + 1].split(">")[1]
        script = """
import os, sys
os.write(1, b'ready')
while data := os.read(0, 4096):
    if data == b'handshake':
        with open(sys.argv[1], 'w') as events:
            print('ready', file=events)
    os.write(1, data)
"""
        return await spawn(sys.executable, "-I", "-c", script, notify, **kwargs)

    monkeypatch.setattr(view.asyncio, "create_subprocess_exec", display_process)
    monkeypatch.setattr(view, "release_inputs", released.set)
    loop = asyncio.get_running_loop()
    sendall = loop.sock_sendall
    blocked = asyncio.Event()

    async def send_input(sock, data):
        if data == b"stall":
            blocked.set()
            await asyncio.sleep(10)
        await sendall(sock, data)

    monkeypatch.setattr(loop, "sock_sendall", send_input)
    async with serve(service.websocket, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/view"

        async def attach(writable=False):
            client = await connect(url, proxy=None)
            await authenticate_viewer(client, key, writable)
            assert await client.recv() == b"ready"
            return client

        async def accepted(client):
            await client.send(b"handshake")
            async with asyncio.timeout(2):
                assert {await client.recv(), await client.recv()} == {b"handshake", "ready"}

        first = await attach(True)
        await accepted(first)
        pending = await attach()
        await pending.send("connected")
        await asyncio.wait_for(pending.wait_closed(), 2)
        assert pending.close_code == 1008
        late = await attach()
        candidate = await attach()
        await first.send(b"still writable")
        assert await first.recv() == b"still writable"
        # 显示不再读取输入时，断流仍需独立触发清理。
        await first.send(b"stall")
        await asyncio.wait_for(blocked.wait(), 2)
        await candidate.send(b"handshake")
        await asyncio.wait_for(closing.wait(), 2)
        await candidate.close()
        replacement = await attach()
        await replacement.send(b"handshake")
        assert await replacement.recv() == b"handshake"
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(replacement.recv(), 0.1)
        finally:
            resume.set()
        assert await asyncio.wait_for(replacement.recv(), 2) == "ready"
        assert released.is_set()
        await asyncio.wait_for(late.wait_closed(), 2)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(first.recv(), 2)
        released.clear()
        await replacement.close()
        monkeypatch.setattr(view, "IDLE_SECONDS", 0.8)
        second = await attach(True)
        await accepted(second)
        await second.send(b"input")
        assert await second.recv() == b"input"
        await second.ping()
        await asyncio.wait_for(second.wait_closed(), 3)
        assert released.is_set()
