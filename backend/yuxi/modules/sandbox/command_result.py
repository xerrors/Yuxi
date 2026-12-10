"""模型命令的工具回执和有界输出窗口。进程是否退出见 ProcessProbeResult。"""

import codecs
from dataclasses import dataclass
from typing import Literal

CommandStatus = Literal["starting", "running", "exited", "timed_out", "cancelled", "not_started", "unknown"]
ACTIVE_COMMAND_STATES = frozenset({"starting", "running"})


@dataclass(frozen=True, slots=True)
class OutputSnapshot:
    """同一执行流的累计字符数与最近输出。"""

    position: int = 0
    tail: str = ""
    incomplete: bool = False

    @property
    def truncated(self) -> bool:
        """只保留部分输出时，末尾长度小于累计字符数。"""
        return self.position > len(self.tail)


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    """命令工具回执，输出范围以本次读取的游标为起点。"""

    status: CommandStatus
    output: str
    next_cursor: int
    truncated: bool
    exit_code: int | None
    cancel_requested: bool
    output_incomplete: bool = False

    @classmethod
    def read(cls, row, cursor: int) -> "CommandReceipt":
        """从同一快照切出增量，已从输出窗口丢失的位置标记为截断。"""
        position = row.output_position
        if not 0 <= cursor <= position:
            raise ValueError("Cursor must be between zero and the latest output position.")
        start = position - len(row.output)
        return cls(
            status=row.status,
            output=row.output[max(0, cursor - start) :],
            next_cursor=position,
            truncated=cursor < start or (cursor == 0 and row.truncated),
            output_incomplete=row.output_incomplete,
            exit_code=row.exit_code,
            cancel_requested=row.cancel_requested_at is not None,
        )


class CommandOutput:
    """单一写入者解码输出，执行器可并发读取不可变快照。"""

    def __init__(self, budget: int):
        """按 UTF-8 字节限制保留窗口，位置按 Unicode 码点累计。"""
        self.snapshot = OutputSnapshot()
        self._budget = budget
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def append(self, chunk: bytes, *, final: bool = False) -> None:
        """合并本段输出，按完整字符切出预算内的结尾。"""
        text = self._decoder.decode(chunk, final=final).replace("\x00", "�")
        if text:
            tail = (self.snapshot.tail + text).encode()
            if len(tail) > self._budget:
                tail = tail[len(tail) - self._budget :]
            self.snapshot = OutputSnapshot(self.snapshot.position + len(text), tail.decode(errors="ignore"))
