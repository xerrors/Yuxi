"""模型沙盒命令的状态与有界输出。"""

from dataclasses import dataclass
from threading import Event, Lock
from typing import Literal

MODEL_COMMAND_OUTPUT_BYTES = 16 * 1024

CommandStatus = Literal["starting", "running", "exited", "timed_out", "cancelled", "unknown"]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """执行器的观察结果，退出码仅表示实际观测到的命令退出。"""

    status: CommandStatus
    output: str = ""
    exit_code: int | None = None
    truncated: bool = False
    output_tail: str | None = None
    tail_truncated: bool = False


class CommandObservation:
    """在同一次 provider 调用内传递命令 ID、取消和进度。"""

    def __init__(self, command_id: str):
        """初始化该命令独有的停止信号和未启动快照。"""
        self.id = command_id
        self.cancelled = Event()
        self._lock = Lock()
        self._result = CommandResult("starting")

    def update(self, result: CommandResult) -> None:
        """发布最近一次完整快照。"""
        with self._lock:
            if self._result.status == "starting" or self._result.status == "running" and result.status != "starting":
                self._result = result

    def snapshot(self) -> CommandResult:
        """读取本次执行的最近快照。"""
        with self._lock:
            return self._result


def append_output_tail(output: bytearray, chunk: bytes, budget: int) -> bool:
    """在共享字节预算内保留最近输出，并标记是否丢弃了旧字节。"""
    overflow = len(output) + len(chunk) - budget
    if overflow > 0:
        del output[:overflow]
        chunk = chunk[-budget:]
    output.extend(chunk)
    return overflow > 0
