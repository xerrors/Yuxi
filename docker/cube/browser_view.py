"""沙盒浏览器的私有观看连接与输入控制。"""

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import pwd
import secrets
import signal
import stat
import sys
import time
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

# 来宾程序以 -I 启动，只信任镜像内的固定安装目录。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_rfb import MAX_FRAME, RFBSession, ViewError

MAX_REQUEST = 8192
MAX_RESPONSE = 4096
LEASE_SECONDS = 15
QUIET = logging.Logger("browser-view")
QUIET.disabled = True
RUNTIME_READY = "runtime.ready"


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


class Lease:
    """连接的短期人工输入权限。"""

    def __init__(self):
        """为新连接创建不可复用的身份与私有票据。"""
        self.connection_id = secrets.token_urlsafe(24)
        self.token = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + LEASE_SECONDS
        self.enabled = False
        self.epoch = 0
        self.websocket = None
        self.rfb = None

    def disable(self):
        """先关闭输入门，再排队释放该连接已按下的键和按钮。"""
        self.enabled = False
        self.epoch += 1
        if self.rfb is not None:
            self.rfb.release_inputs()


class Viewer:
    """拥有单个 viewer 连接、私有 IPC 和人工键鼠租约。"""

    def __init__(self, home: Path):
        """为本次 sidecar 进程创建独立身份。"""
        self.home = home
        self.instance_id = secrets.token_urlsafe(24)
        self.lease = None

    async def request(self, request: dict) -> dict:
        """只操作当前连接。键鼠开关仅作用于该连接。"""
        if not isinstance(request, dict):
            raise ViewError("invalid request")
        action = request.get("action")
        if not isinstance(action, str) or action not in {"connect", "status", "takeover", "release", "heartbeat", "disconnect"}:
            raise ViewError("invalid action")
        fields = {"action"} if action == "connect" else {"action", "instance_id", "connection_id"}
        if set(request) != fields:
            raise ViewError("invalid request fields")
        if action == "connect":
            if not browser_ready(self.home):
                raise ViewError("browser not started", code="browser_not_started")
            lease = Lease()
            old = self.lease
            self.lease = lease
            if old is not None:
                await self.drop(old)
        else:
            lease = self.lease
            if lease is None:
                raise ViewError("connection not found", code="connection_not_found")
            if request["instance_id"] != self.instance_id:
                raise ViewError("stale instance", code="stale_instance")
            if request["connection_id"] != lease.connection_id or not self.live(lease):
                raise ViewError("stale connection", code="stale_connection")
        if action == "heartbeat":
            lease.deadline = time.monotonic() + LEASE_SECONDS
        if action == "disconnect":
            await self.drop(lease)
        elif action == "release":
            lease.disable()
            if lease.rfb is not None:
                await asyncio.wait_for(lease.rfb.writer.drain(), 1)
        elif action == "takeover" and not lease.enabled:
            lease.epoch += 1
            lease.enabled = True
        if action != "disconnect" and not self.live(lease):
            raise ViewError("stale connection", code="stale_connection")
        result = {
            "instance_id": self.instance_id,
            "connection_id": lease.connection_id,
            "input_enabled": lease.enabled,
        }
        if action == "connect":
            result["token"] = lease.token
        return result

    def live(self, lease: Lease) -> bool:
        """在每次输入与身份验证处执行硬租约边界。"""
        return self.lease is lease and bool(lease.token) and time.monotonic() < lease.deadline

    async def drop(self, lease: Lease):
        """撤销连接、释放按下状态并断流。"""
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
            and secrets.compare_digest(headers[0].encode(), ("Bearer " + lease.token).encode())
        )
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
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.home / "view.rfb"), 3)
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
            async with asyncio.timeout(3):
                raw = await reader.readline()
                if not raw.endswith(b"\n") or len(raw) > MAX_REQUEST:
                    raise ViewError("invalid request size")
                reply = await self.request(json.loads(raw))
        except ViewError as exc:
            reply = {"status": "failed", "error": {"code": "viewer_unavailable"}}
            # 只有连接与绑定失效需要让调用方区分；其余失败保持无诊断信息。
            if exc.code:
                reply["error"] = {"code": exc.code}
        except (OSError, ValueError, TimeoutError, RecursionError):
            reply = {"status": "failed", "error": {"code": "viewer_unavailable"}}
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
                await asyncio.start_unix_server(self.ipc, path=path, limit=MAX_REQUEST) as ipc,
            ):
                os.chmod(path, 0o600)
                while not stopping.is_set() and os.getppid() == parent_pid:
                    lease = self.lease
                    if lease is not None and lease.token:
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
        home = browser_home()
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
        reply = asyncio.run(asyncio.wait_for(unix_json(home / "view.sock", request), 3))
        sys.stdout.buffer.write(json_bytes(reply))
        return 1 if reply.get("status") == "failed" else 0
    except (FileNotFoundError, ConnectionRefusedError):
        sys.stdout.buffer.write(b'{"status":"failed","error":{"code":"browser_not_started"}}\n')
        return 1
    except (ViewError, OSError, ValueError, KeyError, TimeoutError, RecursionError):
        sys.stdout.buffer.write(b'{"status":"failed","error":{"code":"viewer_unavailable"}}\n')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
