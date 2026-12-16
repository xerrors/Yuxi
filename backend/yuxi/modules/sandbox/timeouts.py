"""同步操作的来宾执行时限和调用方等待预算，单位为秒。"""

from dataclasses import dataclass

# 允许首次创建或唤醒环境，停止时再留出探测及隔离时间。
_PREPARE = 75
_SETTLE = 15


@dataclass(frozen=True, slots=True)
class OperationTimeout:
    """HTTP 等待覆盖准备、来宾执行与收尾，执行计时只从进程启动算起。"""

    execution: int
    prepare: int = _PREPARE

    @property
    def http(self) -> int:
        return self.prepare + self.execution + _SETTLE


DISK_USAGE = OperationTimeout(10)
VERIFY_ENV = OperationTimeout(30)
SCHEDULE_CHECK = OperationTimeout(20)
SKILL_FETCH = OperationTimeout(300)
# 浏览器已在准备阶段绑定目标，后续核验和启动不再创建或唤醒环境。
BROWSER_STATUS = OperationTimeout(10, prepare=0)
# 冷启动最多 45 秒，首次授权还允许重启 Chromium 并完成扩展交接。
BROWSER_START = OperationTimeout(120, prepare=0)

# 原生浏览器启动需要额外等待虚拟显示和 Chromium 就绪。
VIEWER_START = OperationTimeout(65, prepare=0)
