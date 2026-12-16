"""Viewer 的 RFB 客户端消息解析与输入授权。"""

import asyncio
import struct

MAX_FRAME = 65536
MAX_CLIPBOARD = 65536


class ViewError(Exception):
    """拒绝无效协议、过期租约或未确认的输入控制状态。"""

    def __init__(self, message: str, code: str | None = None):
        """code 只区分连接和租约错误，不携带任何诊断信息。"""
        super().__init__(message)
        self.code = code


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
                if record[4] not in {8, 16, 32} or not 0 < record[5] <= record[4] or record[6] > 1 or record[7] > 1:
                    raise ViewError("invalid pixel format")
            elif kind == 2:
                # 不宣告剪贴板、resize、power、扩展按键或其它带新客户端消息的扩展。
                safe = {0, 1, 2, 4, 5, 6, 7, 16, -223, -224, -239, -240}
                encodings = [
                    value
                    for (value,) in struct.iter_unpack("!i", record[4:])
                    if value in safe or -256 <= value <= -247 or -32 <= value <= -23
                ]
                record = struct.pack("!BBH", 2, 0, len(encodings)) + b"".join(struct.pack("!i", value) for value in encodings)
            elif kind in {3, 4} and record[1] > 1:
                raise ViewError("invalid input flag")
            self.stage = next_stage
            if kind != 6:
                yield kind, record, record_permission


class RFBSession:
    """持有一条 Unix RFB 流及其已转发的按下状态。"""

    def __init__(self, service, lease, writer: asyncio.StreamWriter):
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
                if received_permission is None or received_permission != self.lease.epoch or not self.lease.enabled:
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
