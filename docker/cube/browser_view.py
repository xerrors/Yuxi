"""托管浏览器的私有显示栈、连接租约和只读优先 RFB 网关。"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import pwd
import secrets
import select
import signal
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

MAX_REQUEST = 8192
MAX_RESPONSE = 4096
MAX_FRAME = 65536
MAX_CLIPBOARD = 65536
LEASE_SECONDS = 15
BINDING_FIELDS = {"device_id", "revision", "browser_origin"}
X11_LOCK_DIRECTORY = Path("/tmp")
X11_SOCKET_DIRECTORY = Path("/tmp/.X11-unix")
QUIET = logging.getLogger("browser-view")
QUIET.disabled = True
QUIET.addHandler(logging.NullHandler())
QUIET.propagate = False


class ViewError(Exception):
    """拒绝无效协议、过期租约或未确认的交接。"""

    def __init__(self, message: str, code: str | None = None):
        """code 只区分连接与绑定失效，不携带任何诊断信息。"""
        super().__init__(message)
        self.code = code


def free_display_number() -> int:
    """崩溃残留的 Xserver 会占住编号，只选择当前没有任何端点的显示号。"""
    for number in range(99, 160):
        lock = X11_LOCK_DIRECTORY / f".X{number}-lock"
        socket = X11_SOCKET_DIRECTORY / f"X{number}"
        if not lock.exists() and not socket.exists():
            return number
    raise ViewError("display unavailable")


def start_display(home: str | Path) -> Display:
    """启动唯一显示栈并设置 launcher 环境；调用返回对象关闭，不删除 profile。"""
    home = Path(home)
    if home != managed_home():
        raise ViewError("private home required")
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
        self.lock = None
        self.previous = {}
        self.number = free_display_number()
        self.environment = {"DISPLAY": f":{self.number}", "XAUTHORITY": str(home / "view.xauth")}

    def start(self):
        """通过 Xserver 就绪管道启动无 TCP 的显示及 viewer。"""
        self.lock = os.open(
            self.home / "view.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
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
        authority = struct.pack("!H", 65535) + b"".join(
            struct.pack("!H", len(value)) + value for value in fields
        )
        fd = os.open(
            self.environment["XAUTHORITY"],
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "wb") as output:
            output.write(authority)
        self.previous = {key: os.environ.get(key) for key in self.environment}
        os.environ.update(self.environment)
        env = dict(os.environ, HOME=str(self.home))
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
            if (
                not select.select([read_fd], [], [], 10)[0]
                or os.read(read_fd, 32) != f"{self.number}\n".encode()
            ):
                raise ViewError("display unavailable")
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)

        for command in (
            ["/usr/bin/openbox", "--sm-disable"],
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
                str(Path(__file__).resolve()),
                "serve",
                str(os.getpid()),
            ],
        ):
            self.children.append(
                subprocess.Popen(
                    command,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    umask=0o077,
                )
            )
        deadline = time.monotonic() + 10
        while not all(
            (self.home / name).is_socket() for name in ("view.rfb", "view.sock")
        ):
            if time.monotonic() >= deadline or any(
                child.poll() is not None for child in self.children
            ):
                raise ViewError("viewer unavailable")
            time.sleep(0.05)
        if any(child.poll() is not None for child in self.children):
            raise ViewError("viewer unavailable")

    def close(self):
        """按 viewer、VNC、窗口管理器、Xserver 顺序回收本次进程。"""
        for child in reversed(self.children):
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        self.children.clear()
        if self.lock is not None:
            for name in ("view.xauth", "view.rfb", "view.sock"):
                (self.home / name).unlink(missing_ok=True)
            os.close(self.lock)
            self.lock = None
        for key, previous in self.previous.items():
            if os.environ.get(key) == self.environment[key]:
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
        self.previous.clear()

    __call__ = close


class RFBParser:
    """按记录解析客户端字节流，限制大小并拒绝未支持的扩展消息。"""

    def __init__(self):
        """初始化协商阶段和跨分片输入的授权代次。"""
        self.buffer = bytearray()
        self.stage = "version"
        self.permission = None

    def feed(self, data: bytes, permission: int | None):
        """产出完整记录；授权取首字节代次，剪贴板永不产出。"""
        if not isinstance(data, bytes) or len(data) > MAX_FRAME:
            raise ViewError("invalid frame")
        if not self.buffer:
            self.permission = permission
        self.buffer.extend(data)
        while self.buffer:
            kind = None
            next_stage = self.stage
            if self.stage == "version":
                size = 12
            elif self.stage in {"security", "init"}:
                size = 1
            else:
                kind = self.buffer[0]
                if kind == 0:
                    size = 20
                elif kind == 2:
                    if len(self.buffer) < 4:
                        return
                    count = struct.unpack_from("!H", self.buffer, 2)[0]
                    if count > 256:
                        raise ViewError("too many encodings")
                    size = 4 + 4 * count
                elif kind == 3:
                    size = 10
                elif kind == 4:
                    size = 8
                elif kind == 5:
                    size = 6
                elif kind == 6:
                    if len(self.buffer) < 8:
                        return
                    length = struct.unpack_from("!I", self.buffer, 4)[0]
                    if length > MAX_CLIPBOARD:
                        raise ViewError("clipboard too large")
                    size = 8 + length
                else:
                    raise ViewError("unsupported message")
            if len(self.buffer) < size:
                return
            record = bytes(self.buffer[:size])
            del self.buffer[:size]
            record_permission = self.permission
            self.permission = permission
            if self.stage == "version":
                if record not in {b"RFB 003.003\n", b"RFB 003.007\n", b"RFB 003.008\n"}:
                    raise ViewError("unsupported version")
                next_stage = "init" if record == b"RFB 003.003\n" else "security"
            elif self.stage == "security":
                if record != b"\x01":
                    raise ViewError("None security required")
                next_stage = "init"
            elif self.stage == "init":
                if record not in {b"\x00", b"\x01"}:
                    raise ViewError("invalid client init")
                record = b"\x01"
                next_stage = "records"
            elif kind == 0:
                if (
                    record[4] not in {8, 16, 32}
                    or not 0 < record[5] <= record[4]
                    or record[6] > 1
                    or record[7] > 1
                ):
                    raise ViewError("invalid pixel format")
            elif kind == 2:
                # 不宣告剪贴板、resize、power、扩展按键或其它带新客户端消息的扩展。
                safe = {0, 1, 2, 4, 5, 6, 7, 16, -223, -224, -239, -240}
                encodings = [
                    value
                    for (value,) in struct.iter_unpack("!i", record[4:])
                    if value in safe or -256 <= value <= -247 or -32 <= value <= -23
                ]
                record = struct.pack("!BBH", 2, 0, len(encodings)) + b"".join(
                    struct.pack("!i", value) for value in encodings
                )
            elif kind in {3, 4} and record[1] > 1:
                raise ViewError("invalid input flag")
            self.stage = next_stage
            if kind != 6:
                yield kind, record, record_permission


class Lease:
    """连接的短期权限；不拥有扩展的持久 human 状态。"""

    def __init__(self, binding: dict):
        """为新连接创建不可复用的身份与私有票据。"""
        self.connection_id = secrets.token_urlsafe(24)
        self.token = secrets.token_urlsafe(32)
        self.binding = binding
        self.deadline = time.monotonic() + LEASE_SECONDS
        self.enabled = False
        self.takeover_requested = False
        self.epoch = 0
        self.websocket = None
        self.rfb = None

    def disable(self):
        """先关闭输入门，再排队释放该连接已按下的键和按钮。"""
        self.enabled = False
        self.takeover_requested = False
        self.epoch += 1
        if self.rfb is not None:
            self.rfb.release_inputs()


class RFBSession:
    """持有一条 Unix RFB 流及其已转发的按下状态。"""

    def __init__(self, service: Viewer, lease: Lease, writer: asyncio.StreamWriter):
        """绑定当前租约，按连接隔离协议缓冲和输入状态。"""
        self.service = service
        self.lease = lease
        self.writer = writer
        self.parser = RFBParser()
        self.keys = set()
        self.buttons = 0
        self.position = (0, 0)

    def forward(self, data: bytes):
        """只向仍获确认的控制租约转发键盘和指针记录。"""
        if not self.service.live(self.lease):
            return
        permission = self.lease.epoch if self.lease.enabled else None
        for kind, record, received_permission in self.parser.feed(data, permission):
            if kind in {4, 5}:
                if (
                    received_permission is None
                    or received_permission != self.lease.epoch
                    or not self.lease.enabled
                ):
                    continue
                if not self.service.live(self.lease):
                    continue
                if kind == 4:
                    key = struct.unpack_from("!I", record, 4)[0]
                    if record[1]:
                        if len(self.keys) >= 256 and key not in self.keys:
                            raise ViewError("too many held keys")
                        self.keys.add(key)
                    else:
                        self.keys.discard(key)
                else:
                    self.buttons, *position = struct.unpack_from("!BHH", record, 1)
                    self.position = tuple(position)
            self.writer.write(record)

    def release_inputs(self):
        """释放确实转发过的按下状态；不记录输入内容。"""
        if not self.writer.is_closing():
            for key in self.keys:
                self.writer.write(struct.pack("!BBHI", 4, 0, 0, key))
            if self.buttons:
                self.writer.write(struct.pack("!BBHH", 5, 0, *self.position))
        self.keys.clear()
        self.buttons = 0


class Viewer:
    """拥有单个 viewer 连接、私有 IPC 和扩展交接时序。"""

    def __init__(self, home: Path):
        """为本次 sidecar 进程创建独立身份。"""
        self.home = home
        self.instance_id = secrets.token_urlsafe(24)
        self.lease = None
        self.handoff_lock = asyncio.Lock()

    async def request(self, request: dict) -> dict:
        """逐次核对绑定与租约，只有 connect 回传一次性连接票据。"""
        if not isinstance(request, dict):
            raise ViewError("invalid request")
        action = request.get("action")
        binding = request.get("binding")
        if not isinstance(action, str) or action not in {
            "connect",
            "status",
            "takeover",
            "release",
            "heartbeat",
            "disconnect",
        }:
            raise ViewError("invalid action")
        self.check_binding(binding)
        if action == "connect":
            lease = Lease(binding)
            old = self.lease
            self.lease = lease
            if old is not None:
                await self.drop(old)
        else:
            lease = self.lease
            if lease is None:
                raise ViewError("connection not found", code="connection_not_found")
            if request.get("instance_id") != self.instance_id:
                raise ViewError("stale instance", code="stale_instance")
            if request.get("connection_id") != lease.connection_id or not self.live(
                lease
            ):
                raise ViewError("stale connection", code="stale_connection")
            if binding != lease.binding:
                raise ViewError("binding changed", code="stale_binding")
        if action == "heartbeat":
            lease.deadline = time.monotonic() + LEASE_SECONDS
        if action in {"takeover", "release", "disconnect"}:
            lease.disable()
            if lease.rfb is not None:
                await asyncio.wait_for(lease.rfb.writer.drain(), 1)
        epoch = lease.epoch
        if action == "disconnect":
            await self.drop(lease)
        command = action if action in {"takeover", "release"} else "status"
        try:
            mode = await self.handoff(command, lease, epoch)
            self.check_binding(binding)
        except (
            ViewError,
            OSError,
            ValueError,
            TimeoutError,
            RecursionError,
            asyncio.CancelledError,
        ):
            if self.lease is lease and lease.epoch == epoch:
                lease.disable()
            raise
        if action != "disconnect" and (not self.live(lease) or lease.epoch != epoch):
            raise ViewError("stale connection", code="stale_connection")
        if action == "release" and mode != "agent":
            raise ViewError("handoff unconfirmed", code="handoff_unconfirmed")
        if action == "takeover":
            if mode not in {"requesting", "human"}:
                # 排空超时后扩展回到 agent：保持只读，并让调用方区分于服务故障。
                raise ViewError("handoff unconfirmed", code="handoff_unconfirmed")
            lease.takeover_requested = True
        if mode == "human" and lease.takeover_requested and not lease.enabled:
            lease.epoch += 1
            lease.enabled = True
        elif mode != "human" and lease.enabled:
            lease.disable()
        result = {
            "instance_id": self.instance_id,
            "connection_id": lease.connection_id,
            "mode": mode,
        }
        if action == "connect":
            result["token"] = lease.token
        return result

    async def handoff(self, action: str, lease: Lease, epoch: int) -> str:
        """串行化交接副作用；status 不等待在途接管，允许心跳续租。"""
        async with asyncio.timeout(35):
            if action == "status":
                reply = await unix_json(
                    self.home / "control.sock",
                    {"action": "handoff", "command": {"action": action}},
                )
            else:
                async with self.handoff_lock:
                    self.check_binding(lease.binding)
                    if not self.live(lease) or lease.epoch != epoch:
                        raise ViewError("stale connection", code="stale_connection")
                    reply = await unix_json(
                        self.home / "control.sock",
                        {"action": "handoff", "command": {"action": action}},
                    )
        if (
            not isinstance(reply, dict)
            or reply.get("status") == "failed"
            or not isinstance(reply.get("mode"), str)
            or reply["mode"] not in {"agent", "requesting", "human"}
        ):
            raise ViewError("handoff failed")
        return reply["mode"]

    def check_binding(self, binding):
        """严格比较绑定三元组，禁止 bool 冒充 revision；不读取或输出多余凭据。"""
        if (
            not isinstance(binding, dict)
            or set(binding) != BINDING_FIELDS
            or type(binding.get("revision")) is not int
            or binding["revision"] < 1
            or any(
                not isinstance(binding.get(key), str) or not binding[key]
                for key in ("device_id", "browser_origin")
            )
        ):
            raise ViewError("invalid binding")
        fd = os.open(self.home / "binding.json", os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            raw = source.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ViewError("invalid binding file")
        stored = json.loads(raw)
        if (
            not isinstance(stored, dict)
            or type(stored.get("revision")) is not int
            or {key: stored.get(key) for key in BINDING_FIELDS} != binding
        ):
            raise ViewError("binding changed", code="stale_binding")

    def live(self, lease: Lease) -> bool:
        """在每次输入与身份验证处执行硬租约边界。"""
        return (
            self.lease is lease
            and bool(lease.token)
            and time.monotonic() < lease.deadline
        )

    async def drop(self, lease: Lease):
        """撤销连接、释放按下状态并断流；绝不向扩展发送 release。"""
        lease.token = ""
        lease.disable()
        if lease.rfb is not None:
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(lease.rfb.writer.drain(), 1)
            lease.rfb.writer.close()
        if lease.websocket is not None:
            await lease.websocket.close(code=1008, reason="connection ended")

    async def authorize(self, connection, request):
        """只接受固定路径的 Bearer 票据，不接受 URL secret 或重复连接。"""
        lease = self.lease
        headers = request.headers.get_all("Authorization")
        valid = (
            request.path == "/view"
            and lease is not None
            and self.live(lease)
            and lease.websocket is None
            and len(headers) == 1
            and secrets.compare_digest(
                headers[0].encode(), ("Bearer " + lease.token).encode()
            )
        )
        if valid:
            try:
                self.check_binding(lease.binding)
            except (ViewError, OSError, ValueError, RecursionError):
                valid = False
        if not valid:
            return connection.respond(401, "unauthorized\n")
        # 在 HTTP 升级前占位；即使握手随后失败，关闭监听也会撤销此票据。
        lease.websocket = connection
        asyncio.create_task(self.connection_closed(lease, connection))
        return None

    async def connection_closed(self, lease: Lease, connection):
        """HTTP 握手失败及 WS 断开都回收本连接权限。"""
        await connection.wait_closed()
        if lease.websocket is connection:
            lease.token = ""
            lease.disable()
            if lease.rfb is not None:
                lease.rfb.writer.close()

    async def websocket(self, connection):
        """透传服务端二进制 RFB，并逐条过滤客户端消息。"""
        lease = self.lease
        if lease is None or lease.websocket is not connection or not self.live(lease):
            await connection.close(code=1008, reason="connection ended")
            return
        reader = writer = None
        tasks = []
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.home / "view.rfb"), 3
            )
            if not self.live(lease):
                raise ViewError("stale connection")
            lease.rfb = RFBSession(self, lease, writer)
            tasks = [
                asyncio.create_task(self.rfb_to_websocket(reader, connection, lease)),
                asyncio.create_task(self.websocket_to_rfb(connection, lease)),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (ViewError, OSError, ValueError, TimeoutError, ConnectionClosed):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.drop(lease)
            if writer is not None:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    async def rfb_to_websocket(self, reader, connection, lease):
        """分块转发帧，不存储、不解释或记录屏幕内容。"""
        while self.live(lease):
            data = await reader.read(MAX_FRAME)
            if not data or not self.live(lease):
                return
            await connection.send(data)

    async def websocket_to_rfb(self, connection, lease):
        """每个客户端分片在当前租约内解析与排队。"""
        async for data in connection:
            if not self.live(lease):
                return
            lease.rfb.forward(data)
            await lease.rfb.writer.drain()

    async def ipc(self, reader, writer):
        """处理一条限长换行 JSON；所有失败只输出稳定的无凭据结果。"""
        try:
            async with asyncio.timeout(40):
                raw = await reader.readline()
                if not raw.endswith(b"\n") or len(raw) > MAX_REQUEST:
                    raise ViewError("invalid request size")
                reply = await self.request(json.loads(raw))
        except ViewError as exc:
            reply = {"status": "failed"}
            # 只有连接与绑定失效需要让调用方区分；其余失败保持无诊断信息。
            if exc.code:
                reply["error"] = exc.code
        except (OSError, ValueError, TimeoutError, RecursionError):
            reply = {"status": "failed"}
        try:
            writer.write(json_bytes(reply))
            await asyncio.wait_for(writer.drain(), 1)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def run(self, parent_pid: int):
        """绑定 guest WS 与私有 IPC，并在关闭、父进程退出或租约过期时回收。"""
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stopping.set)
        path = self.home / "view.sock"
        os.umask(0o077)
        try:
            async with (
                serve(
                    self.websocket,
                    "0.0.0.0",
                    6081,
                    process_request=self.authorize,
                    max_size=MAX_FRAME,
                    max_queue=4,
                    compression=None,
                    logger=QUIET,
                    close_timeout=1,
                    open_timeout=5,
                ),
                await asyncio.start_unix_server(
                    self.ipc, path=path, limit=MAX_REQUEST
                ) as ipc,
            ):
                os.chmod(path, 0o600)
                while not stopping.is_set() and os.getppid() == parent_pid:
                    lease = self.lease
                    if lease is not None and lease.token:
                        try:
                            self.check_binding(lease.binding)
                        except (ViewError, OSError, ValueError, RecursionError):
                            lease.deadline = 0
                        if not self.live(lease):
                            await self.drop(lease)
                    try:
                        await asyncio.wait_for(stopping.wait(), 0.25)
                    except TimeoutError:
                        pass
                ipc.close()
        finally:
            if self.lease is not None:
                await self.drop(self.lease)
            path.unlink(missing_ok=True)


def managed_home() -> Path:
    """仅使用专用系统账号的私有 home，忽略可注入的 HOME。"""
    account = pwd.getpwnam("managed-browser")
    home = Path(account.pw_dir)
    info = home.lstat()
    if (
        os.geteuid() != account.pw_uid
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != account.pw_uid
        or info.st_mode & 0o077
    ):
        raise ViewError("private account required")
    state = home / ".local/state/abridge-client-browser"
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o077:
        raise ViewError("private state required")
    return state


def json_bytes(value: dict) -> bytes:
    """输出一条限长 JSON，不附带内部异常或诊断信息。"""
    data = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
    if len(data) > MAX_RESPONSE:
        raise ViewError("response too large")
    return data


async def unix_json(path: Path, request: dict) -> dict:
    """向固定私有端点发送一条 JSON 并读取有界回执。"""
    reader, writer = await asyncio.open_unix_connection(path, limit=MAX_RESPONSE)
    try:
        data = json.dumps(request, separators=(",", ":")).encode() + b"\n"
        if len(data) > MAX_REQUEST:
            raise ViewError("request too large")
        writer.write(data)
        await writer.drain()
        raw = await reader.readline()
        if not raw.endswith(b"\n") or len(raw) > MAX_RESPONSE:
            raise ViewError("invalid response size")
        reply = json.loads(raw)
        if not isinstance(reply, dict):
            raise ViewError("invalid response")
        return reply
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


def main() -> int:
    """固定 serve/request CLI；请求与票据只通过私有 stdin/stdout。"""
    try:
        home = managed_home()
        if len(sys.argv) == 3 and sys.argv[1] == "serve":
            asyncio.run(Viewer(home).run(int(sys.argv[2])))
            return 0
        if sys.argv[1:] != ["request"]:
            raise ViewError("invalid command")
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ViewError("request too large")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ViewError("invalid request")
        reply = asyncio.run(
            asyncio.wait_for(unix_json(home / "view.sock", request), 40)
        )
        sys.stdout.buffer.write(json_bytes(reply))
        return 1 if reply.get("status") == "failed" else 0
    except (ViewError, OSError, ValueError, KeyError, TimeoutError, RecursionError):
        sys.stdout.buffer.write(b'{"status":"failed"}\n')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
