"""模型沙盒命令的状态与有界输出。"""

from dataclasses import dataclass
from typing import Literal

COMMAND_PREVIEW_CHARS = 1024
COMMAND_RESULT_TAIL_CHARS = 160
# UTF-8 每个字符最多四字节；执行器截字节后由存储边界截字符。
MODEL_COMMAND_OUTPUT_BYTES = 4 * COMMAND_PREVIEW_CHARS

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
    result_tail: str | None = None


def append_output_tail(output: bytearray, chunk: bytes, budget: int) -> bool:
    """在共享字节预算内保留最近输出，并标记是否丢弃了旧字节。"""
    overflow = len(output) + len(chunk) - budget
    if overflow > 0:
        del output[:overflow]
        chunk = chunk[-budget:]
    output.extend(chunk)
    return overflow > 0
