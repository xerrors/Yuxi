"""GitHub 查询协议和创建事件游标，供独立收件与助理跟进使用。"""

import asyncio
import re
from datetime import datetime
from time import time

import httpx

from yuxi.infrastructure.observability.logging import logger


async def fetch_new_items(client, feed, id_field, cursor, repository, *, wait_on_rate_limit: bool = False) -> tuple[dict, bool, bool]:
    """按创建时间翻页；完全读完游标所在秒，再以共享编号区分同秒创建。"""
    items = {}
    page = 1
    cutoff = cursor[0] if cursor else None
    params = {"sort": "created", "direction": "desc", "per_page": 100}
    if feed == "issues":
        params["state"] = "all"
    while True:
        response = await fetch_github_page(client, feed, {**params, "page": page}, repository, wait_on_rate_limit=wait_on_rate_limit)
        entries = response.json()
        if not isinstance(entries, list):
            raise ValueError(f"GitHub {feed} 响应须为数组")
        for item in entries:
            key = creation_key(item, id_field)
            if cutoff is None:
                cutoff = key[0]  # 初次读取只需覆盖最新一秒，避免回扫仓库全部历史。
            if key[0] < cutoff:
                return items, page > 1, False
            if cursor is None or key > cursor:
                items.setdefault(key, item)
        if "next" not in response.links:
            return items, page > 1, page == 1 and not entries
        page += 1


async def fetch_issue(client, repository: str, number: int, *, wait_on_rate_limit: bool = False) -> dict | None:
    """读取指定共享编号的 Issue 或 PR，核对响应所指条目。"""
    try:
        response = await fetch_github_page(client, f"issues/{number}", {}, repository, wait_on_rate_limit=wait_on_rate_limit)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (301, 404, 410):
            return None
        raise
    item = response.json()
    if creation_key(item, "number")[1] != number:
        raise ValueError("GitHub 条目与请求编号不符")
    return item


def creation_key(item: dict, id_field: str) -> tuple[str, int]:
    """只用 GitHub UTC 秒级时间和可持久化的正整数编号推进游标。"""
    if not isinstance(item, dict):
        raise ValueError("GitHub 条目响应须为对象")
    stamp, number = item.get("created_at"), item.get(id_field)
    # SQLite 按文本顺序比较时间；固定宽度与有效的日历日期缺一不可。
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp):
        raise ValueError("GitHub 创建时间须为 UTC 秒级时间")
    datetime.fromisoformat(stamp)
    if type(number) is not int or not 1 <= number <= 2**63 - 1:
        raise ValueError("GitHub 条目编号无效")
    return stamp, number


def has_secondary_rate_limit_message(response: httpx.Response) -> bool:
    """GitHub 的次级限流可能只有错误正文，没有重试或配额响应头。"""
    return "secondary rate limit" in response.text.lower()


async def fetch_github_page(client, feed: str, params: dict, repository: str, *, wait_on_rate_limit: bool = False) -> httpx.Response:
    """请求一页，由调用方选择是否等待 GitHub 限流窗口。"""
    retries = 0
    while True:
        response = await client.get(f"https://api.github.com/repos/{repository}/{feed}", params=params)
        if not wait_on_rate_limit or response.status_code not in (403, 429):
            response.raise_for_status()
            return response
        retry_after = response.headers.get("retry-after", "")
        exhausted = response.headers.get("x-ratelimit-remaining") == "0"
        reset = response.headers.get("x-ratelimit-reset", "")
        delays = []
        if retry_after.isdecimal():
            delays.append(int(retry_after))
        if exhausted and reset.isdecimal():
            delays.append(int(reset) - time())
        if delays:
            delay = max(1, *delays)
        elif response.status_code == 429 or exhausted or has_secondary_rate_limit_message(response):
            delay = 60 * 2**retries
        else:
            response.raise_for_status()
        logger.warning("GitHub [{}] 第 {} 页限流，暂停 GitHub 请求 {} 秒", feed, params.get("page", 1), delay)
        await asyncio.sleep(delay)
        # 两个来源共用 GitHub 配额；放弃当前页之前也须等完这一窗口。
        if retries == 3:
            response.raise_for_status()
        retries += 1
