"""个人浏览器私有 WebSocket。每条连接使用独立的 x11vnc，模式在启动时固定。"""

import asyncio
import ctypes
import hmac
import logging
import os
import secrets
import signal
import socket
import sys
from contextlib import asynccontextmanager, suppress

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

MAX_FRAME = 65536
IDLE_SECONDS = 90
QUIET = logging.Logger("browser-view")
QUIET.disabled = True


async def authenticate(ws, key):
    """每条连接重新质询，签名按方向和模式隔离，不复用票据。"""
    nonce = await ws.recv()
    if not isinstance(nonce, bytes) or len(nonce) != 32:
        raise ValueError
    salt = secrets.token_bytes(32)
    challenge = nonce + salt
    await ws.send(salt + hmac.digest(key, b"guest" + challenge, "sha256"))
    proof = await ws.recv()
    if not isinstance(proof, bytes) or proof[:1] not in (b"r", b"w"):
        raise ValueError
    if not hmac.compare_digest(proof[1:], hmac.digest(key, proof[:1] + challenge, "sha256")):
        raise ValueError
    return proof[:1] == b"w"


def release_inputs():
    """在专用 X 显示释放残留按键和按钮，覆盖 VNC 进程异常退出。"""
    x11 = ctypes.CDLL("libX11.so.6")
    xtest = ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    display = ctypes.c_void_p(x11.XOpenDisplay(None))
    if not display:
        return
    try:
        keys = ctypes.create_string_buffer(32)
        x11.XQueryKeymap(display, keys)
        for code in range(8, 256):
            if keys.raw[code // 8] & (1 << (code % 8)):
                xtest.XTestFakeKeyEvent(display, code, 0, 0)
        for button in range(1, 9):
            xtest.XTestFakeButtonEvent(display, button, 0, 0)
    finally:
        x11.XCloseDisplay(display)


@asynccontextmanager
async def vnc(writable):
    """x11vnc 独占私有流。只读由服务端执行，握手和键鼠通知走单独的匿名管道。"""
    loop = asyncio.get_running_loop()
    r, w = os.pipe()
    with os.fdopen(w, "wb"), os.fdopen(r, "rb") as source:
        events = asyncio.StreamReader(limit=4096)
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(events), source)
        sink = f"/proc/{os.getpid()}/fd/{w}"
        command = [
            "/usr/bin/x11vnc",
            "-norc",
            "-inetd",
            "-safer",
            "-o",
            "/dev/null",
            "-nosel",
            "-no6",
            "-rfbversion",
            "3.8",
            "-afteraccept",
            f"echo ready >{sink}",
        ]
        if writable:
            command += ["-input", "KMB", "-pipeinput", f"tee:/bin/cat >{sink}"]
        else:
            command += ["-viewonly"]
        local, peer = socket.socketpair()
        process = None
        try:
            with peer:
                process = await asyncio.create_subprocess_exec(
                    *command, stdin=peer, stdout=peer, stderr=asyncio.subprocess.DEVNULL
                )
            local.setblocking(False)
            yield local, events
        finally:
            transport.close()
            local.close()
            if process:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                await process.wait()
                if writable:
                    release_inputs()


class Viewer:
    """只有完成 VNC 握手的窗口才可替换更早的连接，包括尚在等待的候选。"""

    def __init__(self, key):
        self.key = key
        self.windows = {}
        self.writer = asyncio.Lock()

    async def websocket(self, ws):
        if ws.request.path != "/view" or ws.request.headers.get_all("Origin"):
            await ws.close(1008)
            return
        try:
            async with asyncio.timeout(5):
                writable = await authenticate(ws, self.key)
            if writable:
                if self.writer.locked():
                    raise ValueError
                async with self.writer:
                    await self.stream(ws, True)
            else:
                await self.stream(ws, False)
        except (ValueError, TimeoutError, OSError, ConnectionClosed):
            await ws.close(1008)

    async def accept_window(self, ws):
        """按接入顺序交接，等旧进程退出并释放键鼠后才通知新窗口。"""
        if ws.state is not State.OPEN:
            raise ValueError
        windows = list(self.windows)
        older = windows[: windows.index(ws)]
        # 由各连接在清理完成后自行移除。即使本次交接中断，后续窗口仍须等待它们。
        pending = [self.windows[old] for old in older]
        await asyncio.gather(*(old.close() for old in older))
        await asyncio.gather(*(done.wait() for done in pending))
        await ws.send("ready")

    async def stream(self, ws, writable):
        """透明转发二进制流。超时只看显示进程报告的输入事件，不保存内容。"""
        loop = asyncio.get_running_loop()
        idle = asyncio.timeout(None)
        # Runner 复核实例、API 复核登录后，客户端才能收到 RFB 版本并回应。
        handshake = asyncio.timeout(15)
        finished = self.windows[ws] = asyncio.Event()
        try:
            async with vnc(writable) as (sock, events):

                async def display():
                    while data := await loop.sock_recv(sock, MAX_FRAME):
                        await ws.send(data)

                async def forward():
                    first = True
                    async for data in ws:
                        if not isinstance(data, bytes) or ws.state is not State.OPEN:
                            raise ValueError
                        if first:
                            handshake.reschedule(loop.time() + 12)
                            first = False
                        await loop.sock_sendall(sock, data)

                async def activity():
                    while line := await events.readline():
                        if line == b"ready\n":
                            handshake.reschedule(None)
                            await self.accept_window(ws)
                            if writable:
                                idle.reschedule(loop.time() + IDLE_SECONDS)
                        elif writable and line.startswith((b"Keysym ", b"Pointer ")):
                            idle.reschedule(loop.time() + IDLE_SECONDS)

                async with handshake, idle:
                    # 即使显示进程停止读取，也要让断流打断正在等待的输入写入。
                    tasks = [asyncio.create_task(job()) for job in (display, forward, activity, ws.wait_closed)]
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            del self.windows[ws]
            finished.set()


async def run(parent_pid):
    """仅由浏览器宿主通过私有管道启动，父进程退出或连接失联时关闭画面。"""
    key = sys.stdin.buffer.read(32)
    if len(key) != 32:
        raise ValueError
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    async with serve(
        Viewer(key).websocket,
        "0.0.0.0",
        6081,
        max_size=MAX_FRAME,
        max_queue=4,
        compression=None,
        logger=QUIET,
        close_timeout=1,
        open_timeout=5,
        ping_interval=5,
        ping_timeout=6,
    ):
        sys.stdout.buffer.write(b"1")
        sys.stdout.buffer.flush()
        while os.getppid() == parent_pid and not stop.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 1)


if __name__ == "__main__":
    asyncio.run(run(int(sys.argv[1])))
