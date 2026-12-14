"""将 HTTP 客户端断开传给本次请求拥有的同步操作。"""

import asyncio
from collections.abc import Awaitable

from fastapi import HTTPException, Request


async def until_disconnected[T](request: Request, operation: Awaitable[T]) -> T:
    """只在请求体解析完成后调用。断连或上层取消时，等待操作的清理逻辑结束。"""

    async def wait_for_disconnect() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.ensure_future(operation)
    disconnected = asyncio.create_task(wait_for_disconnect())
    try:
        await asyncio.wait((task, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise HTTPException(status_code=499, detail="请求已断开")
    finally:
        disconnected.cancel()
        task.cancel()
        await asyncio.gather(task, disconnected, return_exceptions=True)
