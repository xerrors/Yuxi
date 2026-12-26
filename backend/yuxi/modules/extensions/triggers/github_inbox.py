"""轮询指定 GitHub 仓库并把新事件交给已注册的收件实现。"""

import argparse
import asyncio
import json
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import httpx
from sqlalchemy.exc import SQLAlchemyError

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.extensions.triggers.github import creation_key, fetch_issue, fetch_new_items
from yuxi.shared.github import normalize_repository


@dataclass(frozen=True)
class TriggerInboxEvent:
    """外部触发器交给接收域的不可变事件快照。"""

    external_id: str
    source_url: str | None
    title: str
    content: str


TriggerInboxReceiver = Callable[..., Awaitable[None]]
_trigger_receiver: TriggerInboxReceiver | None = None


def register_trigger_receiver(receiver: TriggerInboxReceiver) -> None:
    """由拥有收件域的模块注册事件接收实现。"""
    global _trigger_receiver
    _trigger_receiver = receiver


async def _receive_trigger_events(db, *, uid: str, source: str, events: list[TriggerInboxEvent]) -> None:
    """通过已注册的接收端提交事件，触发器本身不依赖具体收件域。"""
    if _trigger_receiver is None:
        raise RuntimeError("GitHub 收件接收端未注册")
    await _trigger_receiver(db, uid=uid, source=source, events=events)


DEFAULT_REPOSITORY = "xerrors/Yuxi"
# 复用已部署的创建游标。讨论评论使用独立的 GitHub ID 与首次启用基线。
FEEDS = {
    "issues": ("github_cursor", "number"),
    "issues/comments": ("github_issue_comment_cursor", "id"),
}


async def main() -> None:
    """每十五分钟尝试接收一次，失败时保留上次成功游标。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", required=True, help="已创建个人助理的 Yuxi 用户 UID")
    parser.add_argument("--state-file", required=True, type=Path, help="持久化轮询游标的 SQLite 文件，父目录须可写")
    parser.add_argument("--repo", type=repository_name, default=DEFAULT_REPOSITORY, help="GitHub 仓库 owner/name")
    parser.add_argument("--comments", action="store_true", help="同时接收整个仓库的 issue 评论与 PR 会话评论")
    args = parser.parse_args()
    if _trigger_receiver is None:
        raise RuntimeError("GitHub 收件接收端未注册，请使用 yuxi.modules.assistant.services.github_inbox 入口")
    feeds = tuple(FEEDS) if args.comments else ("issues",)

    headers = {"Accept": "application/vnd.github+json"}
    if token := os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    load_models()
    pg_manager.initialize()
    pg_manager.require_initialized()
    try:
        async with httpx.AsyncClient(headers=headers, timeout=30) as client:
            while True:
                for feed in feeds:
                    try:
                        await poll(client, pg_manager.get_async_session_context, args.uid, args.state_file, feed=feed, repository=args.repo)
                    except sqlite3.Error as exc:
                        logger.error(
                            "[{}] GitHub Inbox 游标读写失败，15 分钟后重试：{}", feed, getattr(exc, "sqlite_errorname", type(exc).__name__)
                        )
                    except httpx.HTTPStatusError as exc:
                        logger.error("[{}] GitHub 请求失败，15 分钟后重试：HTTP {}", feed, exc.response.status_code)
                    except (OSError, SQLAlchemyError) as exc:
                        # 数据库异常可能包含连接参数与事件原文，日志只显示异常类型。
                        logger.error("[{}] Inbox 数据库接收失败，15 分钟后重试：{}", feed, type(exc).__name__)
                    except Exception as exc:
                        logger.error("[{}] GitHub Inbox 轮询失败，15 分钟后重试：{}.{}", feed, type(exc).__module__, type(exc).__name__)
                await asyncio.sleep(900)
    finally:
        await pg_manager.close()


def repository_name(value: str) -> str:
    """解析仓库标识，保留既有来源的链接与游标身份。"""
    try:
        repository = normalize_repository(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return DEFAULT_REPOSITORY if repository == DEFAULT_REPOSITORY.lower() else repository


async def poll(client, sessions, uid: str, state_file: Path, *, feed: str = "issues", repository: str = DEFAULT_REPOSITORY) -> None:
    """首次成功读取建立基线；以后必须先提交整批 Inbox 再推进游标。"""
    table, id_field = FEEDS[feed]
    cursor_key = uid
    if repository != DEFAULT_REPOSITORY:
        # 旧表的 UID 是任意字符串；其他仓库使用独立表，防止组合键与旧 UID 碰撞。
        table += "_by_repo"
        cursor_key = json.dumps([uid, repository])
    with closing(sqlite3.connect(state_file)) as state, state:
        state.execute(f"CREATE TABLE IF NOT EXISTS {table} (uid TEXT PRIMARY KEY, created_at TEXT NOT NULL, number INTEGER NOT NULL)")
        cursor = state.execute(f"SELECT created_at, number FROM {table} WHERE uid = ?", (cursor_key,)).fetchone()
        items, paginated, empty_list = await fetch_new_items(client, feed, id_field, cursor, repository, wait_on_rate_limit=True)
        latest = max(items, default=cursor or ("", 0))
        if cursor is not None and paginated:
            # GitHub 的页码指向实时列表。复读同一创建范围，避免前页删除导致下一页首项前移。
            confirmed, _, _ = await fetch_new_items(client, feed, id_field, cursor, repository, wait_on_rate_limit=True)
            if items.keys() != {key for key in confirmed if key <= latest}:
                latest = cursor
                logger.warning("GitHub Inbox [{}] 分页结果发生变化，本轮接收已见事件，保留游标待复查", feed)
            # 合并两次已见事件并保留首次快照；复读期间新到的条目由下轮游标继续覆盖。
            items = confirmed | items
        if empty_list and feed == "issues":
            # 单条详情只能证明该事件存在；列表游标仍由上面的完整列表读取推进。
            item = await read_next_issue(client, repository, cursor)
            if item is not None:
                items[creation_key(item, "number")] = item
        events = [inbox_event(item, feed, repository) for _, item in sorted(items.items())] if cursor is not None else []
        async with sessions() as db:
            await _receive_trigger_events(db, uid=uid, source="github", events=events)
        # 网络限流等待不持有 SQLite 写锁；并行扫描只更新自己读取的旧游标。
        written = state.execute(
            f"INSERT INTO {table} VALUES (?, ?, ?) ON CONFLICT(uid) DO UPDATE "
            "SET created_at=excluded.created_at, number=excluded.number WHERE created_at IS ? AND number IS ?",
            (cursor_key, *latest, *(cursor or (None, None))),
        ).rowcount
    if not written:
        logger.info("GitHub Inbox [{}] 其他轮询已推进游标，本轮已完成接收", feed)
        return
    logger.info("GitHub Inbox [{}] {}：扫描事件数={} 游标={}", feed, "已建立基线" if cursor is None else "已扫描", len(events), latest)


async def read_next_issue(client, repository: str, cursor) -> dict | None:
    """列表首页为空时按下一个共享编号核实详情；初次基线须等完整列表。"""
    number = cursor[1] + 1 if cursor else 1
    item = await fetch_issue(client, repository, number, wait_on_rate_limit=True)
    if item is None:
        return None
    if cursor is None:
        logger.warning("GitHub Inbox [{}] 列表为空但已有条目，等待列表可读后建立基线", repository)
        raise ValueError("GitHub 初次基线尚不完整")
    return item if creation_key(item, "number") > cursor else None


def inbox_event(item: dict, feed: str, repository: str) -> TriggerInboxEvent:
    """标题用于浏览，原链接、作者和正文片段用于按原事项交接。"""
    if feed == "issues":
        number = item["number"]
        kind = "PR" if "pull_request" in item else "Issue"
        path = "pull" if kind == "PR" else "issues"
        url = f"https://github.com/{repository}/{path}/{number}"
        event_id = url
        title = f"{repository} 新建 {kind} #{number}：{item['title']}"
        details = ""
    else:
        url = item["html_url"]
        match = re.fullmatch(
            rf"https://github\.com/{re.escape(repository)}/(?:issues|pull)/([1-9][0-9]*)#issuecomment-([1-9][0-9]*)", url, re.IGNORECASE
        )
        if (
            not match
            or int(match[2]) != item["id"]
            or item["issue_url"].lower() != f"https://api.github.com/repos/{repository.lower()}/issues/{match[1]}"
        ):
            raise ValueError("GitHub 评论原文地址与所属条目或评论编号不符")
        number = match[1]
        parent = url.partition("#")[0]
        title = f"{repository} #{number} 新增讨论评论"
        event_id = f"https://api.github.com/repos/{repository}/{feed}/{item['id']}"
        author = (item.get("user") or {}).get("login") or "未知"
        details = f"\n所属条目：{parent}\n评论作者：{author}"
    body = item.get("body") or ""
    limit = 4000
    if len(body) > limit:
        details += f"\n正文共 {len(body)} 个字符，仅展示前 {limit} 个字符。请打开原文链接核对完整内容。"
        body = body[:limit]
    content = f"{title}\n创建时间：{item['created_at']}\n链接：{url}{details}\n\n{body}"
    return TriggerInboxEvent(
        external_id=event_id, source_url=url, title=title[:160].replace("\x00", "\ufffd"), content=content.replace("\x00", "\ufffd")
    )


if __name__ == "__main__":
    asyncio.run(main())
