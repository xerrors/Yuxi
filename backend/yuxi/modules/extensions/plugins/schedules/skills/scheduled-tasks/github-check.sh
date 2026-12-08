#!/bin/bash
# 将此文件复制到个人空间，修改下面的规则，再把相对路径填入计划。
# event 为 issue_created、pull_created、issue_state 或 pull_state。
repository='xerrors/Yuxi'
event='issue_created'
number=''
states='' # 状态事件使用逗号分隔的 closed,reopened,merged；merged 仅用于 PR。

exec python3 - "$repository" "$event" "$number" "$states" <<'PYTHON'
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class GitHubPlanTrigger:
    repository: str
    event: str
    number: int | None
    states: list[str]


@dataclass(frozen=True)
class Page:
    data: object
    has_next: bool


def fetch_github_page(feed, params, repository):
    """查询 GitHub 公共数据；限流、断流或解析错误保留现有游标。"""
    url = f"https://api.github.com/repos/{repository}/{feed}?{urlencode(params)}"
    request = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "Yuxi-Scheduled-Check"})
    with urlopen(request, timeout=8) as response:
        data = response.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise ValueError("GitHub 页面过大")
        return Page(json.loads(data), 'rel="next"' in response.headers.get("Link", ""))


def normalize_repository(value: str) -> str:
    """校验 owner/name，并规范 GitHub 不区分大小写的仓库标识。"""
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", value) or value.split("/")[1] in {".", ".."}:
        raise ValueError("仓库须使用 owner/name 格式")
    return value.lower()



def fetch_new_items(feed, id_field, cursor, repository) -> tuple[dict, bool, bool]:
    """按创建时间翻页；完全读完游标所在秒，再以共享编号区分同秒创建。"""
    items = {}
    page = 1
    cutoff = cursor[0] if cursor else None
    params = {"sort": "created", "direction": "desc", "per_page": 100}
    if feed == "issues":
        params["state"] = "all"
    while True:
        response = fetch_github_page(feed, {**params, "page": page}, repository)
        entries = response.data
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
        if not response.has_next:
            return items, page > 1, page == 1 and not entries
        page += 1


def fetch_issue(repository: str, number: int) -> dict | None:
    """读取指定共享编号的 Issue 或 PR，核对响应所指条目。"""
    try:
        response = fetch_github_page(f"issues/{number}", {}, repository)
    except HTTPError as exc:
        if exc.code in (301, 404, 410):
            return None
        raise
    item = response.data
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


def observe(
    trigger: GitHubPlanTrigger,
    cursor: tuple[str, int] | None,
    *,
    checked_at: datetime,
) -> tuple[list[tuple[str, datetime, str]], tuple[str, int]]:
    """返回本轮命中的稳定事件身份、时间、正文和可提交游标。"""
    repo = trigger.repository
    legacy_empty = cursor == ("", 0)
    if legacy_empty:
        cursor = None
    # 空页只有这次观察时间可以作为起点，后续不能补跑起点之前的历史事件。
    baseline = cursor or _cursor_at(checked_at)
    if trigger.event.endswith("_created"):
        items, paginated, empty_list = fetch_new_items("issues", "number", cursor, repo)
        if empty_list and (cursor is None or legacy_empty) and fetch_issue(repo, 1) is not None:
            raise ValueError("GitHub 初次基线尚不完整")
        if paginated:
            confirmed, _, _ = fetch_new_items("issues", "number", cursor, repo)
            latest = max(items, default=baseline)
            confirmed_keys = confirmed.keys() if cursor is None else {key for key in confirmed if key <= latest}
            if confirmed_keys != items.keys():
                raise ValueError("GitHub 列表在分页期间发生变化，稍后重试")
        latest = max(items, default=baseline)
        if cursor is None:
            return [], latest
        events = []
        for (stamp, number), item in sorted(items.items()):
            pull = "pull_request" in item
            if pull != (trigger.event == "pull_created"):
                continue
            title = item.get("title")
            if not isinstance(title, str):
                raise ValueError("GitHub 条目标题无效")
            path = "pull" if pull else "issues"
            label = "PR" if pull else "Issue"
            detail = f"{repo} 新建 {label} #{number}\nhttps://github.com/{repo}/{path}/{number}\n{title}"
            events.append((f"created:{number}", datetime.fromisoformat(stamp), detail))
        return events, latest

    pull = trigger.event == "pull_state"
    path = "pulls" if pull else "issues"
    observed, paginated = _read_state_events(repo, trigger.number)
    if paginated:
        confirmed, _ = _read_state_events(repo, trigger.number)
        latest = max(observed, default=baseline)
        comparable = confirmed if cursor is None else {key: kind for key, kind in confirmed.items() if key <= latest}
        if comparable != observed:
            raise ValueError("GitHub 状态事件在分页期间发生变化，稍后重试")
    # 先读事件列表，再用状态详情消解尚未完整可见的合并。
    target = (fetch_github_page(f"{path}/{trigger.number}", {}, repo)).data
    if not isinstance(target, dict):
        raise ValueError("GitHub 状态对象响应格式无效")
    if not pull and "pull_request" in target:
        raise ValueError("这个编号属于 PR，请选择 PR 状态变化")
    closed_at = target.get("closed_at")
    if (
        not pull
        and isinstance(closed_at, str)
        and cursor is not None
        and closed_at >= cursor[0]
        and not any(stamp == closed_at and kind == "closed" for (stamp, _), kind in observed.items())
    ):
        raise ValueError("GitHub 关闭事件尚未完整可见，稍后重试")
    last_reopen_before_merge = None
    if pull:
        merge = min((key for key, kind in observed.items() if kind == "merged"), default=None)
        merged_at = target.get("merged_at") or (merge[0] if merge else None)
        if merged_at:
            if merge is None:
                # 先可见的伴随关闭可能编号更大，不得越过尚不可见的合并。
                raise ValueError("GitHub 合并事件尚未完整可见，稍后重试")
            # 秒级时间相同时，已重开的关闭仍是独立事件。
            last_reopen_before_merge = max(
                (key for key, kind in observed.items() if kind == "reopened" and key[0] == merged_at and key < merge),
                default=(merged_at, 0),
            )
        elif observed:
            tail = max((key for key, kind in observed.items() if kind in {"closed", "reopened"}), default=None)
            if tail and (cursor is None or tail > cursor) and observed[tail] == "closed" and closed_at != tail[0]:
                raise ValueError("GitHub PR 关闭状态尚未一致，稍后重试")
    latest = max(observed, default=baseline)
    if cursor is None:
        return [], latest
    events = []
    for (stamp, event_id), kind in sorted(observed.items()):
        if (stamp, event_id) <= cursor or kind not in trigger.states:
            continue
        if kind == "closed" and last_reopen_before_merge and (stamp, event_id) >= last_reopen_before_merge:
            continue
        label = {"closed": "关闭", "reopened": "重新打开", "merged": "合并"}[kind]
        path = "pull" if pull else "issues"
        detail = f"{repo} #{trigger.number} {label}\nhttps://github.com/{repo}/{path}/{trigger.number}"
        events.append((f"state:{event_id}", datetime.fromisoformat(stamp), detail))
    return events, max(latest, cursor)


def _read_state_events(repository, number) -> tuple[dict[tuple[str, int], str], bool]:
    """读取指定 Issue 或 PR 的时间线，保留稳定顺序键。"""
    events = {}
    page = 1
    while True:
        response = fetch_github_page(f"issues/{number}/events", {"per_page": 100, "page": page}, repository)
        entries = response.data
        if not isinstance(entries, list):
            raise ValueError("GitHub 状态事件响应格式无效")
        for entry in entries:
            key = creation_key(entry, "id")
            kind = entry.get("event")
            if not isinstance(kind, str):
                raise ValueError("GitHub 状态事件名称无效")
            events[key] = kind
        if not response.has_next:
            return events, page > 1
        page += 1


def _cursor_at(value: datetime) -> tuple[str, int]:
    """把检查时间转换为 GitHub 秒级创建游标。"""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), 0


def main():
    """首轮建立基线；每次只交出最早的一个匹配，后续按游标继续。"""
    repo, event, number, states = sys.argv[1:]
    states = sorted(set(states.split(","))) if states else []
    repo = normalize_repository(repo)
    if event not in {"issue_created", "pull_created", "issue_state", "pull_state"}:
        raise ValueError("无效的 GitHub 事件")
    if event.endswith("_state"):
        valid_states = {"closed", "reopened", "merged"} if event == "pull_state" else {"closed", "reopened"}
        if not number.isdecimal() or not 1 <= int(number) < 2**31 or not states or set(states) - valid_states:
            raise ValueError("无效的 GitHub 条目或状态")
    elif number or states:
        raise ValueError("新建事件只需要仓库")
    trigger = GitHubPlanTrigger(repo, event, int(number) if number else None, states)
    scope = [repo, event, number, states]
    saved = json.loads(os.environ.get("YUXI_CHECK_CURSOR", "null")) or {}
    cursor = tuple(saved["position"]) if saved.get("scope") == scope else None
    checked_at = datetime.fromisoformat(os.environ["YUXI_CHECK_SCHEDULED_FOR"])
    events, position = observe(trigger, cursor, checked_at=checked_at)
    result = None
    if events:
        key, stamp, body = events[0]
        if len(events) > 1:
            position = (_cursor_at(stamp)[0], int(key.split(":")[1]))
        # 同一仓库的创建编号和时间线事件编号属于不同事件类型。
        result = {"id": f"github:{repo}:{key}", "content": body}
    print("YUXI_CHECK_RESULT_V1")
    print(json.dumps({"cursor": {"scope": scope, "position": position}, "event": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
PYTHON
