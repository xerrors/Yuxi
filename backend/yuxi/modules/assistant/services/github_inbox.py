"""Assistant GitHub 收件轮询的部署入口。"""

import asyncio

# 导入时注册通用触发器接收端。
from yuxi.modules.assistant.services.inbox import receive_trigger_events  # noqa: F401
from yuxi.modules.extensions.triggers.github_inbox import main as run_trigger


def main() -> None:
    """运行已由 Assistant 收件模块注册的通用 GitHub 轮询器。"""
    asyncio.run(run_trigger())


if __name__ == "__main__":
    main()
