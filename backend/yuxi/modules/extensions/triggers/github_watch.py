"""明确托付的公开 GitHub 条目观察，不读写仓库收件或个人脚本游标。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx

from yuxi.modules.extensions.triggers.github import fetch_issue, has_secondary_rate_limit_message
from yuxi.shared.datetime import utc_now
from yuxi.shared.github import github_reference

WATCH_RETRY = timedelta(minutes=5)
WATCH_INTERVAL = timedelta(minutes=15)
WATCH_CONDITIONS = ("terminal", "closed", "merged")


@dataclass(frozen=True, slots=True)
class GitHubWatchResult:
    """一条公开条件的检查结果，暂不可用时不覆盖旧观察。"""

    outcome: Literal["pending", "failed", "matched"]
    observation: dict | None = None
    error: str | None = None
    retry_at: datetime | None = None


class GitHubWatchBatch:
    """一批公开查询复用同一编号的结果，遇到限流后推迟其余新请求。"""

    def __init__(self):
        self._views: dict[str, dict] = {}
        self._retry_at: datetime | None = None

    def start_page(self) -> None:
        """同一 worker 跨批次保留未到期的限流期限，每批重新核对条目状态。"""
        self._views.clear()
        if self._retry_at is not None and self._retry_at <= utc_now():
            self._retry_at = None

    async def check(self, ref: str, when: str) -> GitHubWatchResult:
        """只核对当前状态，不用历史评论或脚本事件推断终态。"""
        if when not in WATCH_CONDITIONS:
            raise ValueError("GitHub 跟进条件无效")
        if ref not in self._views:
            if self._retry_at is not None:
                return GitHubWatchResult("pending", error="GitHub 限流，本次检查已延后", retry_at=self._retry_at)
            view = await read_github_status(ref)
            self._views[ref] = view
            if view.get("retry_at"):
                self._retry_at = datetime.fromisoformat(view["retry_at"])
        return _watch_result(self._views[ref], when, utc_now())


def _watch_result(view: dict, when: str, now: datetime) -> GitHubWatchResult:
    """区分终态命中、不可能满足的条件和仍需检查的条目。"""
    status = view["status"]
    if status == "unavailable":
        retry_at = datetime.fromisoformat(view["retry_at"]) if view.get("retry_at") else now + WATCH_RETRY
        return GitHubWatchResult("pending", error="GitHub 状态暂不可用，将重试", retry_at=retry_at)
    evidence = {"github_status": status, "observed_at": view["checked_at"]}
    if when == "merged" and view["kind"] == "issue":
        return GitHubWatchResult("failed", evidence, "该引用是 Issue，无法满足合并条件")
    if when == "closed" and status == "merged":
        return GitHubWatchResult("failed", evidence, "PR 已合并，无法满足未合并关闭条件")
    if status == when or (when == "terminal" and status in {"closed", "merged"}):
        return GitHubWatchResult("matched", evidence)
    return GitHubWatchResult("pending", evidence, retry_at=now + WATCH_INTERVAL)


async def read_github_status(ref: str) -> dict:
    """单次查询共享编号，只返回状态、标题和规范的用户跳转地址。"""
    repository, number = github_reference(ref)
    result = {"title": None, "kind": None, "status": "unavailable", "url": f"https://github.com/{repository}/issues/{number}"}
    try:
        async with httpx.AsyncClient(headers={"Accept": "application/vnd.github+json"}, timeout=5.0, follow_redirects=False) as client:
            item = await fetch_issue(client, repository, number)
        if item is not None:
            result.update(_github_item_view(item, repository, number))
    except httpx.HTTPStatusError as exc:
        if retry_at := _rate_limit_reset(exc.response, utc_now()):
            result["retry_at"] = retry_at.isoformat()
    except (httpx.RequestError, ValueError, TypeError, OverflowError):
        # 损坏的外部响应用 unavailable 表达，等待下次重新验证。
        pass
    result["checked_at"] = utc_now().isoformat()
    return result


def _github_item_view(item: dict, repository: str, number: int) -> dict:
    """通过共享编号响应区分 Issue、未合并关闭的 PR 和已合并的 PR。"""
    pull = item.get("pull_request")
    title = item.get("title")
    state = item.get("state")
    kind = "pull" if isinstance(pull, dict) else "issue"
    if state not in ("open", "closed") or ("pull_request" in item and kind != "pull"):
        raise ValueError("GitHub 返回了未知状态")
    if kind == "pull" and state == "closed":
        # 缺失合并字段时无法区分关闭和合并，不猜测终态。
        if "merged_at" not in pull:
            raise ValueError("GitHub PR 缺少合并字段")
        merged_at = pull["merged_at"]
        if merged_at is not None:
            if not isinstance(merged_at, str) or not merged_at.endswith("Z"):
                raise ValueError("GitHub PR 缺少可验证的合并时间")
            datetime.fromisoformat(merged_at)
            state = "merged"
    return {
        "title": title[:240] if isinstance(title, str) and title.strip() else None,
        "kind": kind,
        "status": state,
        "url": f"https://github.com/{repository}/{'pull' if kind == 'pull' else 'issues'}/{number}",
    }


def _rate_limit_reset(response: httpx.Response, now: datetime) -> datetime | None:
    """尊重限流响应中的重试窗口，限制异常头部造成的过长等待。"""
    exhausted = response.headers.get("x-ratelimit-remaining") == "0"
    retry_after = response.headers.get("retry-after", "")
    if response.status_code != 429 and not (
        response.status_code == 403 and (exhausted or retry_after or has_secondary_rate_limit_message(response))
    ):
        return None
    reset = response.headers.get("x-ratelimit-reset", "")
    delays = [int(WATCH_RETRY.total_seconds())]
    if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10:
        delays.append(int(retry_after))
    if exhausted and reset.isascii() and reset.isdecimal() and len(reset) <= 12:
        delays.append(int(reset) - int(now.timestamp()))
    return now + timedelta(seconds=min(max(delays), 3600))
