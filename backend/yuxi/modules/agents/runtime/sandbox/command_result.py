"""模型沙盒命令的状态与有界输出。"""

from dataclasses import dataclass
from typing import Literal

MODEL_COMMAND_OUTPUT_BYTES = 16 * 1024

CommandStatus = Literal["running", "exited", "timed_out", "cancelled", "not_started", "unknown"]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """沙盒执行结果，模型命令只在确认 Shell 退出时携带退出码。"""

    status: CommandStatus
    output: str = ""
    exit_code: int | None = None
    truncated: bool = False
    output_tail: str | None = None
    tail_truncated: bool = False


def append_output_tail(output: bytearray, chunk: bytes, budget: int) -> bool:
    """在共享字节预算内保留最近输出，并标记是否丢弃了旧字节。"""
    overflow = len(output) + len(chunk) - budget
    if overflow > 0:
        del output[:overflow]
        chunk = chunk[-budget:]
    output.extend(chunk)
    return overflow > 0
