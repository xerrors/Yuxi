"""Guest viewer 与运行时入口的协议边界、租约、私有 IPC 及冷启动回归。"""

import asyncio
import importlib.util
import io
import json
import struct
import sys
import types
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

MODULE = Path(__file__).resolve().parents[4] / "docker/cube/browser_view.py"
RUNTIME = Path(__file__).resolve().parents[4] / "docker/cube/browser_runtime.py"
SPEC = importlib.util.spec_from_file_location("browser_view_guest", MODULE)
view = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(view)

VERSION = b"RFB 003.008\n"
NEGOTIATION = VERSION + b"\x01\x01"
KEY_DOWN = struct.pack("!BBHI", 4, 1, 0, 0x61)
KEY_UP = struct.pack("!BBHI", 4, 0, 0, 0x61)
POINTER_DOWN = struct.pack("!BBHH", 5, 1, 31, 47)
POINTER_UP = struct.pack("!BBHH", 5, 0, 31, 47)
FRAME_REQUEST = struct.pack("!BBHHHH", 3, 1, 0, 0, 1360, 900)
PIXEL_FORMAT = bytes.fromhex("00000000 20180001 00ff00ff00ff 100800 000000")
CLIPBOARD = struct.pack("!B3xI", 6, 12) + b"private text"


class Writer:
    """记录协议实际写入字节，而非只统计 mock 次数。"""

    def __init__(self):
        """初始化输出与关闭标志。"""
        self.data = bytearray()
        self.closed = False

    def write(self, data):
        """保存待发送协议字节。"""
        assert not self.closed
        self.data.extend(data)

    async def drain(self):
        """模拟已排队字节完成发送。"""

    def close(self):
        """标记连接已关闭。"""
        self.closed = True

    def is_closing(self):
        """回读流的关闭状态。"""
        return self.closed


@pytest.fixture
def socket_home():
    """Linux Unix socket 路径限长，使用明确的短临时私有目录。"""
    with TemporaryDirectory(prefix="view-", dir="/tmp") as directory:
        home = Path(directory)
        (home / view.RUNTIME_READY).touch()
        yield home


@pytest.fixture
async def guest(socket_home):
    """只运行本地 viewer。不安装 aBridge，也不建立扩展 socket。"""
    service = view.Viewer(socket_home)
    yield service
    if service.lease is not None:
        await service.drop(service.lease)


def command(action, connection=None, **changes):
    """构造不含票据的后续控制请求。"""
    request = {"action": action}
    if connection:
        request.update({key: connection[key] for key in ("instance_id", "connection_id")})
    request.update(changes)
    return request


def rfb_session(service):
    """装配真实过滤器，并让测试直接观察 RFB 输出。"""
    writer = Writer()
    session = view.RFBSession(service, service.lease, writer)
    service.lease.rfb = session
    session.forward(NEGOTIATION)
    writer.data.clear()
    return session, writer


async def test_viewer_cannot_open_before_chromium_is_ready(guest):
    """仅显示服务就绪时，不能创建租约或返回空桌面。"""
    (guest.home / view.RUNTIME_READY).unlink()
    with pytest.raises(view.ViewError) as exc:
        await guest.request(command("connect"))
    assert exc.value.code == "browser_not_started" and guest.lease is None


@pytest.mark.parametrize("chunk_size", [1, 2, 7, 4096])
async def test_fragmented_read_only_allows_settings_frames_but_never_input_or_clipboard(guest, chunk_size):
    """任意切片不改变只读输入边界或记录对齐。"""
    service = guest
    await service.request(command("connect"))
    session, writer = rfb_session(service)
    data = PIXEL_FORMAT + FRAME_REQUEST + KEY_DOWN + POINTER_DOWN + CLIPBOARD + FRAME_REQUEST
    for offset in range(0, len(data), chunk_size):
        session.forward(data[offset : offset + chunk_size])
    assert writer.data == PIXEL_FORMAT + FRAME_REQUEST * 2
    assert not session.keys and not session.buttons


@pytest.mark.parametrize("version,client", [(b"RFB 003.003\n", b"\x00"), (b"RFB 003.007\n", b"\x01\x00"), (VERSION, b"\x01\x00")])
def test_fragmented_negotiation_only_allows_none_security_and_shared_init(version, client):
    """协商也按字节解析，不把尾随输入当作握手透明转发。"""
    parser = view.RFBParser()
    records = []
    for value in version + client + KEY_DOWN:
        records.extend(parser.feed(bytes([value]), None))
    assert b"".join(record for kind, record, _ in records if kind is None) == version + b"\x01" * len(client)
    assert records[-1] == (4, KEY_DOWN, None)


@pytest.mark.parametrize(
    "data",
    [
        b"\xfb",
        b"\xfa",
        b"\xff",
        b"\x01",
        b"\x96",
        b"\xf8",
        struct.pack("!B3xI", 6, 65537),
        struct.pack("!B3xI", 6, 0xFFFFFFFF),
        struct.pack("!BBH", 2, 0, 257),
        bytes.fromhex("00000000 40180001 00ff00ff00ff 100800 000000"),
        struct.pack("!BBHI", 4, 2, 0, 0x61),
    ],
)
def test_unsupported_or_oversized_records_fail_when_header_is_fragmented(data):
    """resize、power、未知扩展与超限长度在产生副作用前被拒绝。"""
    parser = view.RFBParser()
    list(parser.feed(NEGOTIATION, None))
    output = []
    with pytest.raises(view.ViewError):
        for value in data:
            output.extend(parser.feed(bytes([value]), 1))
    assert not output


@pytest.mark.parametrize("data", [b"RFB 003.009\n", VERSION + b"\x02", NEGOTIATION[:-1] + b"\x02", b"x" * 65537, "text"])
def test_invalid_handshake_and_frame_are_rejected(data):
    """拒绝非 None 安全类型、文本帧和超限帧。"""
    with pytest.raises(view.ViewError):
        list(view.RFBParser().feed(data, None))


def test_extensions_are_not_negotiated_and_max_clipboard_is_discarded():
    """只保留无需新客户端记录的编码，最大合法剪贴板也不透传。"""
    parser = view.RFBParser()
    list(parser.feed(NEGOTIATION, None))
    requested = [0, -223, -308, -309, -258, -312, -313, -1063131698]
    data = struct.pack("!BBH", 2, 0, len(requested)) + b"".join(struct.pack("!i", value) for value in requested)
    assert list(parser.feed(data, None)) == [(2, struct.pack("!BBHii", 2, 0, 2, 0, -223), None)]
    assert list(parser.feed(struct.pack("!B3xI", 6, 65536), None)) == []
    assert list(parser.feed(b"x" * 65536, None)) == []
    assert list(parser.feed(FRAME_REQUEST, None)) == [(3, FRAME_REQUEST, None)]


async def test_input_works_without_abridge_and_release_flushes_keys(guest):
    """虚拟机只依赖当前连接权限，无需扩展或设备凭据。"""
    assert not (guest.home / "control.sock").exists()
    connection = await guest.request(command("connect"))
    assert connection["mode"] == "agent" and not guest.lease.enabled
    session, writer = rfb_session(guest)
    session.forward(KEY_DOWN + POINTER_DOWN)
    assert writer.data == b""
    assert (await guest.request(command("takeover", connection)))["mode"] == "human"
    session.forward(KEY_DOWN + POINTER_DOWN + CLIPBOARD)
    assert writer.data == KEY_DOWN + POINTER_DOWN
    result = await guest.request(command("release", connection))
    assert result["mode"] == "agent" and "token" not in result
    session.forward(KEY_DOWN + POINTER_DOWN)
    assert writer.data == KEY_DOWN + POINTER_DOWN + KEY_UP + POINTER_UP
    assert not session.keys and not session.buttons


async def test_partial_read_only_or_released_input_cannot_cross_a_takeover(guest):
    """首字节收到时的授权不能被后来 takeover 追认。"""
    service = guest
    connection = await service.request(command("connect"))
    session, writer = rfb_session(service)
    session.forward(KEY_DOWN[:3])
    await service.request(command("takeover", connection))
    session.forward(KEY_DOWN[3:])
    assert writer.data == b""
    session.forward(KEY_DOWN[:3])
    await service.request(command("release", connection))
    await service.request(command("takeover", connection))
    session.forward(KEY_DOWN[3:])
    assert writer.data == b""
    session.forward(KEY_DOWN)
    assert writer.data == KEY_DOWN


@pytest.mark.parametrize("action", ["status", "takeover", "release", "heartbeat", "disconnect"])
@pytest.mark.parametrize("field", ["instance_id", "connection_id"])
async def test_every_post_connect_request_requires_both_current_ids(guest, action, field):
    """任何后续动作都不能复用其它服务进程或连接的身份。"""
    service = guest
    connection = await service.request(command("connect"))
    with pytest.raises(view.ViewError, match="stale"):
        await service.request(command(action, connection, **{field: "old"}))


async def test_expired_lease_blocks_input_and_cannot_be_renewed(guest):
    """超时是硬输入边界，不依赖定时清理是否已调度。"""
    service = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))
    session, writer = rfb_session(service)
    session.forward(KEY_DOWN + POINTER_DOWN)
    service.lease.deadline = 0
    session.forward(KEY_DOWN + POINTER_DOWN + FRAME_REQUEST)
    assert writer.data == KEY_DOWN + POINTER_DOWN
    with pytest.raises(view.ViewError, match="stale"):
        await service.request(command("heartbeat", connection))
    await service.drop(service.lease)
    assert writer.data == KEY_DOWN + POINTER_DOWN + KEY_UP + POINTER_UP
    assert writer.closed and not service.lease.enabled


async def test_disconnect_releases_pressed_input_and_reopens_read_only(guest):
    """断线撤销当前人工输入，接续观看默认只读。"""
    service = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))
    session, writer = rfb_session(service)
    session.forward(KEY_DOWN + POINTER_DOWN)
    result = await service.request(command("disconnect", connection))
    assert result["mode"] == "agent" and "token" not in result
    assert writer.data == KEY_DOWN + POINTER_DOWN + KEY_UP + POINTER_UP
    assert writer.closed and not service.lease.token
    assert (await service.request(command("connect")))["mode"] == "agent"


@pytest.fixture
async def websocket_guest(guest):
    """装配真实 WebSocket 与 Unix 字节流，仅替换外部 X11 服务。"""
    service = guest
    received = asyncio.Queue()

    async def rfb(reader, writer):
        """发送 RFB 标识并记录真实接收到的客户端协议字节。"""
        try:
            writer.write(VERSION)
            await writer.drain()
            while data := await reader.read(65536):
                await received.put(data)
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_unix_server(rfb, path=service.home / "view.rfb"):
        async with serve(
            service.websocket,
            "127.0.0.1",
            0,
            process_request=service.authorize,
            max_size=view.MAX_FRAME,
            compression=None,
            close_timeout=0.1,
            logger=view.QUIET,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            yield service, received, f"ws://127.0.0.1:{port}/view"


async def test_websocket_auth_rotation_single_connection_and_binary_only(websocket_guest):
    """真实升级协议拒绝 URL token、无鉴权、第二连接与旋转后的旧票据。"""
    service, received, url = websocket_guest
    first = await service.request(command("connect"))
    header = {"Authorization": "Bearer " + first["token"]}
    for target, headers in [(url, {}), (url + "?token=" + first["token"], header), (url, {"Authorization": "Bearer wrong"})]:
        with pytest.raises(InvalidStatus) as error:
            async with connect(target, additional_headers=headers):
                pytest.fail("unauthorized upgrade")
        assert error.value.response.status_code == 401
    async with connect(url, additional_headers=header) as ws:
        assert await ws.recv() == VERSION
        with pytest.raises(InvalidStatus):
            async with connect(url, additional_headers=header):
                pytest.fail("second connection accepted")
        for part in [NEGOTIATION[:5], NEGOTIATION[5:] + KEY_DOWN + POINTER_DOWN + CLIPBOARD + FRAME_REQUEST]:
            await ws.send(part)
        data = bytearray()
        while len(data) < len(NEGOTIATION + FRAME_REQUEST):
            data.extend(await asyncio.wait_for(received.get(), 1))
        assert data == NEGOTIATION + FRAME_REQUEST
        second = await service.request(command("connect"))
        with pytest.raises(ConnectionClosed):
            await ws.recv()
    with pytest.raises(InvalidStatus):
        async with connect(url, additional_headers=header):
            pytest.fail("stale token accepted")
    async with connect(url, additional_headers={"Authorization": "Bearer " + second["token"]}) as ws:
        assert await ws.recv() == VERSION
        await ws.send("not binary")
        with pytest.raises(ConnectionClosed):
            await ws.recv()


async def test_serve_expires_socket_and_exits_with_parent(guest, monkeypatch):
    """运行真实 serve 循环，超时关闭 WS，父进程退出移除 IPC，撤销输入。"""
    service = guest
    ready = asyncio.Event()
    endpoint = {}
    parent = [12345]

    def local_server(*args, **kwargs):
        """仅将测试监听绑定到随机 loopback 端口，不替换服务器行为。"""
        server = serve(args[0], "127.0.0.1", 0, **kwargs)
        endpoint["server"] = server
        return server

    async def rfb(reader, writer):
        """保持 Unix RFB 连接直到实际 viewer 关闭它。"""
        writer.write(VERSION)
        await writer.drain()
        ready.set()
        await reader.read()
        writer.close()
        await writer.wait_closed()

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(view, "serve", local_server)
    monkeypatch.setattr(view.os, "getppid", lambda: parent[0])
    monkeypatch.setattr(loop, "add_signal_handler", lambda *args: None)
    previous_umask = view.os.umask(0o077)
    async with await asyncio.start_unix_server(rfb, path=service.home / "view.rfb"):
        task = asyncio.create_task(service.run(parent[0]))
        try:
            async with asyncio.timeout(2):
                while not (service.home / "view.sock").exists():
                    if task.done():
                        task.result()
                    await asyncio.sleep(0.001)
            assert (service.home / "view.sock").stat().st_mode & 0o777 == 0o600
            first = await view.unix_json(service.home / "view.sock", command("connect"))
            port = endpoint["server"].server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}/view", additional_headers={"Authorization": "Bearer " + first["token"]}) as ws:
                await ready.wait()
                assert await ws.recv() == VERSION
                service.lease.deadline = 0
                with pytest.raises(ConnectionClosed):
                    await asyncio.wait_for(ws.recv(), 2)
            assert not service.lease.token and not service.lease.enabled
            parent[0] += 1
            await asyncio.wait_for(task, 2)
            assert not (service.home / "view.sock").exists()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            view.os.umask(previous_umask)


async def test_ipc_enforces_bounds_and_only_connect_response_contains_secret(guest):
    """真实 Unix IPC 的超限和非法 JSON 返回固定失败，不泄露票据。"""
    service = guest
    path = service.home / "view.sock"
    async with await asyncio.start_unix_server(service.ipc, path=path, limit=view.MAX_REQUEST):
        first = await view.unix_json(path, command("connect"))
        reply = await view.unix_json(path, command("status", first))
        assert set(reply) == {"instance_id", "connection_id", "mode"}
        for data in [b"x" * 8193 + b"\n", b"[]\n", b'{"action":[]}\n', b"{invalid}\n"]:
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(data)
            await writer.drain()
            raw = await reader.read()
            writer.close()
            await writer.wait_closed()
            assert raw == b'{"status":"failed","error":{"code":"viewer_unavailable"}}\n'
            assert first["token"].encode() not in raw


async def test_ipc_reports_stable_codes_for_stale_connection(guest):
    """失效的连接与绑定经 IPC 回传稳定错误码，其余失败仍不携带诊断信息。"""
    service = guest
    path = service.home / "view.sock"
    async with await asyncio.start_unix_server(service.ipc, path=path, limit=view.MAX_REQUEST):
        first = await view.unix_json(path, command("connect"))
        await view.unix_json(path, command("status", first))
        second = await view.unix_json(path, command("connect"))
        assert await view.unix_json(path, command("status", first)) == {"status": "failed", "error": {"code": "stale_connection"}}
        assert await view.unix_json(path, command("status", second, instance_id="old")) == {
            "status": "failed",
            "error": {"code": "stale_instance"},
        }
        assert await view.unix_json(path, {"action": "status"}) == {"status": "failed", "error": {"code": "viewer_unavailable"}}


@pytest.mark.parametrize("data", [b"x" * 8193, b"[]", b"{", b"[" * 2000 + b"]" * 2000])
def test_cli_rejects_bounded_invalid_stdin_without_tracebacks(monkeypatch, tmp_path, data):
    """CLI 不向输出写入 stdin、内部异常或潜在票据。"""
    output = io.BytesIO()
    monkeypatch.setattr(view, "managed_home", lambda: tmp_path)
    monkeypatch.setattr(view.sys, "argv", [str(MODULE), "request"])
    monkeypatch.setattr(view.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
    monkeypatch.setattr(view.sys, "stdout", SimpleNamespace(buffer=output))
    assert view.main() == 1
    assert output.getvalue() == b'{"status":"failed","error":{"code":"viewer_unavailable"}}\n'


@pytest.mark.parametrize("missing", ["home", "socket"])
def test_cli_reports_browser_not_started_with_the_ipc_error_shape(monkeypatch, socket_home, missing):
    """CLI 的两条未启动路径使用与 IPC 相同的稳定错误结构。"""
    output = io.BytesIO()

    def home():
        """仅替换账号目录读取，socket 路径仍由真实请求处理。"""
        if missing == "home":
            raise FileNotFoundError
        return socket_home

    monkeypatch.setattr(view, "managed_home", home)
    monkeypatch.setattr(view.sys, "argv", [str(MODULE), "request"])
    monkeypatch.setattr(view.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'{"action":"connect"}')))
    monkeypatch.setattr(view.sys, "stdout", SimpleNamespace(buffer=output))
    assert view.main() == 1
    assert output.getvalue() == b'{"status":"failed","error":{"code":"browser_not_started"}}\n'


def test_private_home_ignores_home_env_and_rejects_other_account_or_public_directory(monkeypatch, tmp_path):
    """managed-browser 身份和目录权限属于执行边界，不能由 HOME 覆盖。"""
    uid = tmp_path.stat().st_uid
    monkeypatch.setattr(view.pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(tmp_path), pw_uid=uid))
    monkeypatch.setattr(view.os, "geteuid", lambda: uid)
    monkeypatch.setenv("HOME", "/tmp/not-the-browser-home")
    tmp_path.chmod(0o700)
    state = tmp_path / ".local/state/abridge-client-browser"
    state.mkdir(parents=True, mode=0o700)
    assert view.managed_home() == state
    state.chmod(0o755)
    with pytest.raises(view.ViewError, match="private state"):
        view.managed_home()
    state.chmod(0o700)
    tmp_path.chmod(0o755)
    with pytest.raises(view.ViewError, match="private account"):
        view.managed_home()
    tmp_path.chmod(0o700)
    monkeypatch.setattr(view.os, "geteuid", lambda: uid + 1)
    with pytest.raises(view.ViewError, match="private account"):
        view.managed_home()


def test_display_lock_failure_does_not_remove_other_owners_sockets(tmp_path):
    """未取得显示锁的启动失败不得删除仍在用的显示端点。"""
    sentinel = tmp_path / "view.sock"
    sentinel.write_bytes(b"other display")
    with (tmp_path / "view.lock").open("w") as owner:
        view.fcntl.flock(owner, view.fcntl.LOCK_EX)
        display = view.Display(tmp_path)
        with pytest.raises(view.ViewError, match="already running"):
            display.start()
        display.close()
        assert sentinel.read_bytes() == b"other display"


def test_display_skips_number_occupied_by_orphaned_xserver(monkeypatch, tmp_path):
    """残留锁文件或套接字不能阻塞下次启动，本次启动必须使用探测到的显示号。"""
    (tmp_path / ".X99-lock").write_text("12345")
    (tmp_path / "X11-unix").mkdir()
    (tmp_path / "X11-unix" / "X100").write_text("")
    monkeypatch.setattr(view, "X11_LOCK_DIRECTORY", tmp_path)
    monkeypatch.setattr(view, "X11_SOCKET_DIRECTORY", tmp_path / "X11-unix")
    monkeypatch.setattr(view, "managed_home", lambda: tmp_path)
    recorded = {}

    def unavailable(command, **kwargs):
        """记录真实启动参数与凭据文件，并在产生子进程前失败。"""
        recorded["command"] = command
        recorded["xauth"] = (tmp_path / "view.xauth").read_bytes()
        raise OSError("unavailable")

    monkeypatch.setattr(view.subprocess, "Popen", unavailable)
    with pytest.raises(OSError):
        view.start_display(tmp_path)
    assert recorded["command"][:2] == ["/usr/bin/Xvfb", ":101"]
    assert b"\x00\x03101" in recorded["xauth"]


def test_display_probe_fails_closed_when_every_number_is_occupied(monkeypatch, tmp_path):
    """全部显示号被占用时必须显式失败，不能复用未知归属的显示。"""
    (tmp_path / "X11-unix").mkdir()
    for number in range(99, 160):
        (tmp_path / f".X{number}-lock").write_text("12345")
    monkeypatch.setattr(view, "X11_LOCK_DIRECTORY", tmp_path)
    monkeypatch.setattr(view, "X11_SOCKET_DIRECTORY", tmp_path / "X11-unix")

    with pytest.raises(view.ViewError, match="display unavailable"):
        view.free_display_number()


def test_display_partial_start_failure_restores_environment_and_preserves_profile(monkeypatch, tmp_path):
    """部分启动失败也清理显示私密文件，但不删除 profile 或原 launcher 环境。"""
    (tmp_path / "profile").mkdir()
    profile = tmp_path / "profile" / "state"
    profile.write_bytes(b"profile data")
    monkeypatch.setattr(view, "managed_home", lambda: tmp_path)
    monkeypatch.setenv("DISPLAY", ":old")
    monkeypatch.setenv("XAUTHORITY", "/private/previous-auth")

    def unavailable(*args, **kwargs):
        """模拟 Xserver 无法启动，验证真实文件副作用的回收。"""
        raise OSError("unavailable")

    monkeypatch.setattr(view.subprocess, "Popen", unavailable)
    with pytest.raises(OSError, match="unavailable"):
        view.start_display(tmp_path)
    assert view.os.environ["DISPLAY"] == ":old"
    assert view.os.environ["XAUTHORITY"] == "/private/previous-auth"
    assert not (tmp_path / "view.xauth").exists()
    assert profile.read_bytes() == b"profile data"


async def test_held_key_tracking_is_bounded_and_releases_each_key(guest):
    """大量不同 key-down 不能造成无界状态，已有按键在清理时全部释放。"""
    service = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))
    session, writer = rfb_session(service)
    down = b"".join(struct.pack("!BBHI", 4, 1, 0, key) for key in range(256))
    session.forward(down)
    with pytest.raises(view.ViewError, match="too many held keys"):
        session.forward(struct.pack("!BBHI", 4, 1, 0, 256))
    assert writer.data == down
    await service.drop(service.lease)
    releases = writer.data[len(down) :]
    assert len(releases) == 256 * 8
    assert {struct.unpack("!BBHI", releases[offset : offset + 8]) for offset in range(0, len(releases), 8)} == {
        (4, 0, 0, key) for key in range(256)
    }


@pytest.fixture
def runtime_entry(monkeypatch):
    """在不含 Playwright 的测试进程里加载 guest 运行时入口，只替身第三方导入。"""
    sync_api = types.ModuleType("playwright.sync_api")

    class Unavailable(Exception):
        """替代 Playwright Error，入口测试不启动真实浏览器。"""

    sync_api.Error = Unavailable
    sync_api.sync_playwright = lambda: Unavailable
    package = types.ModuleType("playwright")
    package.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    spec = importlib.util.spec_from_file_location("browser_runtime_guest", RUNTIME)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    # 入口按镜像布局自举 sys.path 并导入同目录查看模块，加载后撤销以免污染同进程的其它测试。
    sys.path.remove(str(RUNTIME.parent))
    monkeypatch.delitem(sys.modules, "browser_view", raising=False)
    return runtime


@pytest.mark.parametrize(
    "action,reply,code",
    [
        ("bridge_status", {"status": "unbound", "active": False}, 0),
        ("bridge_stop", {"status": "unbound", "active": False}, 0),
        ("status", {"status": "not_connected"}, 0),
        ("bridge_start", {"status": "failed"}, 1),
    ],
)
def test_cold_vm_without_private_home_keeps_client_reply_shape(runtime_entry, monkeypatch, action, reply, code):
    """账号目录尚未创建时，接管回执与在线 describe 的离线形状一致，原生状态与失败退出码不变。"""

    def missing_home(*, create: bool = False):
        """冷 VM 上专用账号目录还不存在。"""
        raise FileNotFoundError

    output = io.BytesIO()
    monkeypatch.setattr(runtime_entry, "managed_home", missing_home)
    monkeypatch.setattr(runtime_entry.os, "umask", lambda _mode: 0o077)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "")
    monkeypatch.setattr(runtime_entry.sys, "argv", [str(RUNTIME), action])
    monkeypatch.setattr(runtime_entry.sys, "stdout", SimpleNamespace(buffer=output))
    assert runtime_entry.main() == code
    assert json.loads(output.getvalue()) == reply
