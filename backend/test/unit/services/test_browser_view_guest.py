"""Guest viewer 的协议边界、租约和私有 IPC 回归，不依赖共享浏览器。"""

import asyncio
import importlib.util
import io
import json
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

MODULE = Path(__file__).resolve().parents[4] / "docker/cube/browser_view.py"
SPEC = importlib.util.spec_from_file_location("browser_view_guest", MODULE)
view = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(view)

BINDING = {"device_id": "test-device", "revision": 7, "browser_origin": "https://browser.example.test"}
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
        yield Path(directory)


@pytest.fixture
async def guest(socket_home):
    """用私有 Unix supervisor 回读实际 JSON，模拟扩展的持久模式。"""
    (socket_home / "binding.json").write_text(json.dumps(BINDING))
    service = view.Viewer(socket_home)
    control = SimpleNamespace(mode="agent", commands=[], wait_takeover=None, started=asyncio.Event(), on_release=None, failed=False)

    async def supervisor(reader, writer):
        """按固定 handoff 协议应答，允许测试暂停真实在途请求。"""
        try:
            request = json.loads(await reader.readline())
            assert set(request) == {"action", "command"} and request["action"] == "handoff"
            assert set(request["command"]) == {"action"}
            action = request["command"]["action"]
            control.commands.append(action)
            if action == "takeover":
                control.mode = "requesting"
                control.started.set()
                if control.wait_takeover is not None:
                    await control.wait_takeover.wait()
                control.mode = "human"
            elif action == "release":
                if control.on_release is not None:
                    control.on_release()
                control.mode = "agent"
            else:
                assert action == "status"
            reply = {"status": "failed"} if control.failed else {"mode": control.mode}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_unix_server(supervisor, path=socket_home / "control.sock"):
        yield service, control
        if service.lease is not None:
            await service.drop(service.lease)


def command(action, connection=None, **changes):
    """构造不含票据的后续控制请求。"""
    request = {"binding": dict(BINDING), "action": action}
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


@pytest.mark.parametrize("chunk_size", [1, 2, 7, 4096])
async def test_fragmented_read_only_allows_settings_frames_but_never_input_or_clipboard(guest, chunk_size):
    """任意切片不改变只读输入边界或记录对齐。"""
    service, _ = guest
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


async def test_durable_human_is_read_only_until_explicit_takeover_and_release_flushes_input(guest):
    """human 属于扩展；viewer 必须单独确认控制权并先释放按下状态。"""
    service, control = guest
    control.mode = "human"
    connection = await service.request(command("connect"))
    assert set(connection) == {"instance_id", "connection_id", "mode", "token"}
    assert connection["mode"] == "human" and not service.lease.enabled
    session, writer = rfb_session(service)
    session.forward(KEY_DOWN + POINTER_DOWN)
    assert writer.data == b""
    takeover = await service.request(command("takeover", connection))
    assert set(takeover) == {"instance_id", "connection_id", "mode"}
    session.forward(KEY_DOWN + POINTER_DOWN + CLIPBOARD)
    assert writer.data == KEY_DOWN + POINTER_DOWN

    def check_release_order():
        """扩展收到 release 之前，本地必须已关门并排队 key/button up。"""
        assert not service.lease.enabled
        assert writer.data == KEY_DOWN + POINTER_DOWN + KEY_UP + POINTER_UP

    control.on_release = check_release_order
    result = await service.request(command("release", connection))
    assert result["mode"] == "agent" and "token" not in result
    session.forward(KEY_DOWN + POINTER_DOWN)
    assert writer.data == KEY_DOWN + POINTER_DOWN + KEY_UP + POINTER_UP
    assert not session.keys and not session.buttons


async def test_partial_read_only_or_released_input_cannot_cross_a_takeover(guest):
    """首字节收到时的授权不能被后来 takeover 追认。"""
    service, _ = guest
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


async def test_takeover_waits_for_extension_while_heartbeat_continues(guest):
    """在途扩展命令完成前不开放输入，心跳也不被交接串行锁阻塞。"""
    service, control = guest
    connection = await service.request(command("connect"))
    session, writer = rfb_session(service)
    control.wait_takeover = asyncio.Event()
    task = asyncio.create_task(service.request(command("takeover", connection)))
    await control.started.wait()
    session.forward(KEY_DOWN)
    assert not writer.data and not task.done()
    deadline = service.lease.deadline
    heartbeat = await asyncio.wait_for(service.request(command("heartbeat", connection)), 1)
    assert heartbeat["mode"] == "requesting" and "token" not in heartbeat
    assert service.lease.deadline >= deadline
    control.wait_takeover.set()
    assert (await task)["mode"] == "human"
    session.forward(KEY_DOWN)
    assert writer.data == KEY_DOWN


async def test_nonblocking_takeover_requires_confirmed_status_before_input(guest):
    """慢动作返回 requesting 时只保留意图，状态确认 human 后才开放输入。"""
    service, control = guest
    connection = await service.request(command("connect"))
    original = service.handoff

    async def handoff(action, lease, epoch):
        if action == "takeover":
            return "requesting"
        return await original(action, lease, epoch)

    service.handoff = handoff
    result = await service.request(command("takeover", connection))
    assert result["mode"] == "requesting"
    assert not service.lease.enabled
    control.mode = "human"
    assert (await service.request(command("status", connection)))["mode"] == "human"
    assert service.lease.enabled
    renewed = await service.request(command("connect"))
    assert renewed["mode"] == "human"
    assert not service.lease.enabled


async def test_rotation_during_takeover_cannot_enable_new_connection(guest):
    """旧接管回执不能给刚旋转的租约授权。"""
    service, control = guest
    first = await service.request(command("connect"))
    old = service.lease
    session, writer = rfb_session(service)
    control.wait_takeover = asyncio.Event()
    task = asyncio.create_task(service.request(command("takeover", first)))
    await control.started.wait()
    second = await service.request(command("connect"))
    control.wait_takeover.set()
    with pytest.raises(view.ViewError, match="stale"):
        await task
    assert first["token"] != second["token"] and first["connection_id"] != second["connection_id"]
    assert not old.token and writer.closed and not service.lease.enabled
    session.forward(KEY_DOWN)
    assert not writer.data
    status = await service.request(command("status", second))
    assert status["mode"] == "human" and not service.lease.enabled and "token" not in status


async def test_release_during_pending_takeover_never_temporarily_enables_input(guest):
    """release 先撤销代次，较晚返回的 takeover 不得重新开放。"""
    service, control = guest
    connection = await service.request(command("connect"))
    control.wait_takeover = asyncio.Event()
    takeover = asyncio.create_task(service.request(command("takeover", connection)))
    await control.started.wait()
    release = asyncio.create_task(service.request(command("release", connection)))
    await asyncio.sleep(0)
    control.wait_takeover.set()
    with pytest.raises(view.ViewError, match="stale"):
        await takeover
    assert (await release)["mode"] == "agent" and not service.lease.enabled


async def test_supervisor_failure_is_fail_closed(guest):
    """扩展失败不是 human 确认，不得开放 RFB 输入。"""
    service, control = guest
    connection = await service.request(command("connect"))
    control.failed = True
    with pytest.raises(view.ViewError, match="handoff failed"):
        await service.request(command("takeover", connection))
    assert not service.lease.enabled


async def test_status_failure_revokes_previously_confirmed_input(guest):
    """无法确认扩展现状的心跳不保留旧的输入授权。"""
    service, control = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))
    session, writer = rfb_session(service)
    session.forward(KEY_DOWN)
    control.failed = True
    with pytest.raises(view.ViewError, match="handoff failed"):
        await service.request(command("heartbeat", connection))
    assert not service.lease.enabled and writer.data == KEY_DOWN + KEY_UP
    session.forward(KEY_DOWN)
    assert writer.data == KEY_DOWN + KEY_UP


async def test_queued_old_release_cannot_change_new_connections_extension_mode(guest):
    """取得交接锁之后再次验证租约，避免旧 release 跨连接产生副作用。"""
    service, control = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))
    async with service.handoff_lock:
        pending = asyncio.create_task(service.request(command("release", connection)))
        await asyncio.sleep(0)
        await service.request(command("connect"))
    with pytest.raises(view.ViewError, match="stale"):
        await pending
    assert control.mode == "human" and "release" not in control.commands


@pytest.mark.parametrize("action", ["status", "takeover", "release", "heartbeat", "disconnect"])
@pytest.mark.parametrize("field", ["instance_id", "connection_id"])
async def test_every_post_connect_request_requires_both_current_ids(guest, action, field):
    """任何后续动作都不能复用其它服务进程或连接的身份。"""
    service, control = guest
    connection = await service.request(command("connect"))
    with pytest.raises(view.ViewError, match="stale"):
        await service.request(command(action, connection, **{field: "old"}))
    assert control.commands == ["status"]


@pytest.mark.parametrize(
    "changed",
    [
        dict(BINDING, revision=True),
        dict(BINDING, revision=8),
        dict(BINDING, device_id="other"),
        dict(BINDING, browser_origin="https://other.example.test"),
        dict(BINDING, extra=1),
    ],
)
async def test_binding_requires_exact_values_and_revision_type(guest, changed):
    """拒绝值、字段或 JSON 类型不一致的绑定。"""
    service, control = guest
    with pytest.raises(view.ViewError):
        await service.request(command("connect", binding=changed))
    assert not control.commands


async def test_binding_file_is_reread_before_every_operation(guest):
    """服务启动时的旧绑定缓存不能继续授权。"""
    service, control = guest
    connection = await service.request(command("connect"))
    (service.home / "binding.json").write_text(json.dumps(dict(BINDING, revision=8)))
    with pytest.raises(view.ViewError, match="binding changed"):
        await service.request(command("takeover", connection))
    assert control.commands == ["status"]


async def test_expired_lease_blocks_input_and_cannot_be_renewed(guest):
    """超时是硬输入边界，不依赖定时清理是否已调度。"""
    service, control = guest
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
    assert writer.closed and control.mode == "human" and "release" not in control.commands


async def test_disconnect_releases_pressed_input_but_preserves_durable_human(guest):
    """断线只撤销 viewer，不替用户把持久 human 模式切回 agent。"""
    service, control = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))
    session, writer = rfb_session(service)
    session.forward(KEY_DOWN + POINTER_DOWN)
    result = await service.request(command("disconnect", connection))
    assert result["mode"] == "human" and "token" not in result
    assert writer.data == KEY_DOWN + POINTER_DOWN + KEY_UP + POINTER_UP
    assert writer.closed and not service.lease.token and "release" not in control.commands


@pytest.fixture
async def websocket_guest(guest):
    """装配真实 WebSocket 与 Unix 字节流，仅替换外部 X11 服务。"""
    service, control = guest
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
            yield service, control, received, f"ws://127.0.0.1:{port}/view"


async def test_websocket_auth_rotation_single_connection_and_binary_only(websocket_guest):
    """真实升级协议拒绝 URL token、无鉴权、第二连接与旋转后的旧票据。"""
    service, _, received, url = websocket_guest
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


async def test_serve_expires_socket_without_releasing_extension_and_exits_with_parent(guest, monkeypatch):
    """运行真实 serve 循环，超时关闭 WS，父进程退出移除 IPC，不改变扩展 human。"""
    service, control = guest
    control.mode = "human"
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
            assert control.mode == "human" and "release" not in control.commands
            parent[0] += 1
            await asyncio.wait_for(task, 2)
            assert not (service.home / "view.sock").exists()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            view.os.umask(previous_umask)


async def test_ipc_enforces_bounds_and_only_connect_response_contains_secret(guest):
    """真实 Unix IPC 的超限和非法 JSON 返回固定失败，不泄露票据。"""
    service, _ = guest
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
            assert raw == b'{"status":"failed"}\n'
            assert first["token"].encode() not in raw


async def test_ipc_reports_stable_codes_for_stale_connection_and_binding(guest):
    """失效的连接与绑定经 IPC 回传稳定错误码，其余失败仍不携带诊断信息。"""
    service, _ = guest
    path = service.home / "view.sock"
    async with await asyncio.start_unix_server(service.ipc, path=path, limit=view.MAX_REQUEST):
        first = await view.unix_json(path, command("connect"))
        await view.unix_json(path, command("status", first))
        second = await view.unix_json(path, command("connect"))
        assert await view.unix_json(path, command("status", first)) == {"status": "failed", "error": "stale_connection"}
        assert await view.unix_json(path, command("status", second, instance_id="old")) == {
            "status": "failed",
            "error": "stale_instance",
        }
        (service.home / "binding.json").write_text(json.dumps(dict(BINDING, revision=8)))
        assert await view.unix_json(path, command("status", second)) == {"status": "failed", "error": "stale_binding"}
        assert await view.unix_json(path, {"action": "status"}) == {"status": "failed"}


@pytest.mark.parametrize("data", [b"x" * 8193, b"[]", b"{", b"[" * 2000 + b"]" * 2000])
def test_cli_rejects_bounded_invalid_stdin_without_tracebacks(monkeypatch, tmp_path, data):
    """CLI 不向输出写入 stdin、内部异常或潜在票据。"""
    output = io.BytesIO()
    monkeypatch.setattr(view, "managed_home", lambda: tmp_path)
    monkeypatch.setattr(view.sys, "argv", [str(MODULE), "request"])
    monkeypatch.setattr(view.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
    monkeypatch.setattr(view.sys, "stdout", SimpleNamespace(buffer=output))
    assert view.main() == 1
    assert output.getvalue() == b'{"status":"failed"}\n'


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


async def test_unconfirmed_release_keeps_input_disabled(guest, monkeypatch):
    """扩展尚未确认 agent 的 release 不能报告完成。"""
    service, _ = guest
    connection = await service.request(command("connect"))
    await service.request(command("takeover", connection))

    async def requesting(*args):
        """模拟未完成的扩展交接。"""
        return {"mode": "requesting"}

    monkeypatch.setattr(view, "unix_json", requesting)
    with pytest.raises(view.ViewError, match="unconfirmed") as error:
        await service.request(command("release", connection))
    assert error.value.code == "handoff_unconfirmed"
    assert not service.lease.enabled


async def test_takeover_reverted_after_drain_timeout_stays_read_only(guest):
    """排空超时后扩展回到 agent：不得开放输入，并回传稳定错误码。"""
    service, _ = guest
    connection = await service.request(command("connect"))
    session, writer = rfb_session(service)
    original = service.handoff

    async def handoff(action, lease, epoch):
        """模拟扩展在排空超时后回退到 agent。"""
        if action == "takeover":
            return "agent"
        return await original(action, lease, epoch)

    service.handoff = handoff
    with pytest.raises(view.ViewError, match="unconfirmed") as error:
        await service.request(command("takeover", connection))
    assert error.value.code == "handoff_unconfirmed"
    assert not service.lease.enabled
    session.forward(KEY_DOWN + POINTER_DOWN)
    assert writer.data == b""


async def test_held_key_tracking_is_bounded_and_releases_each_key(guest):
    """大量不同 key-down 不能造成无界状态，已有按键在清理时全部释放。"""
    service, _ = guest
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
