"""GitHub 状态读取按固定地址核对精确编号和合并事实。"""

from datetime import UTC, datetime, timedelta

import pytest

from yuxi.modules.extensions.triggers import github_watch

pytestmark = pytest.mark.asyncio
ISSUES = "https://api.github.com/repos/example/demo/issues"
CREATED = "2026-11-24T06:15:39Z"


async def test_public_github_status_keeps_pull_merge_and_fixed_navigation(httpx_mock):
    """从 Issue 共享编号解析 PR 合并，外部链接字段不能改变跳转目标。"""
    httpx_mock.add_response(
        url=f"{ISSUES}/17",
        json={
            "number": 17,
            "created_at": CREATED,
            "state": "closed",
            "title": "修正快照",
            "pull_request": {"merged_at": "2026-12-01T07:30:11Z", "html_url": "https://example.invalid"},
        },
    )
    view = await github_watch.read_github_status("github:Example/Demo#17")
    assert (view["kind"], view["status"], view["title"]) == ("pull", "merged", "修正快照")
    assert view["url"] == "https://github.com/example/demo/pull/17"


async def test_unknown_merge_fact_cannot_appear_as_closed(httpx_mock):
    """GitHub 响应丢失合并字段时，跟进调度器只能看到暂不可用。"""
    httpx_mock.add_response(url=f"{ISSUES}/1", json={"number": 1, "created_at": CREATED, "state": "closed", "pull_request": {}})
    assert (await github_watch.read_github_status("github:example/demo#1"))["status"] == "unavailable"


async def test_github_ref_rejects_non_resource_paths():
    """越界仓库段不得进入出站请求。"""
    with pytest.raises(ValueError, match="owner/name"):
        await github_watch.read_github_status("github:example/..#1")


@pytest.mark.parametrize(
    ("status", "response", "delay"),
    [
        (429, {"headers": {"retry-after": "20"}}, 300),
        (429, {"headers": {"retry-after": "7200"}}, 3600),
        (403, {"headers": {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1893456600"}}, 600),
        (403, {"json": {"message": "You have exceeded a Secondary Rate Limit."}}, 300),
    ],
)
async def test_public_watch_defers_new_refs_without_reusing_inbox_credentials(monkeypatch, httpx_mock, status, response, delay):
    """只在明确限流时推迟本批其余编号，不借部署方的仓库收件令牌。"""
    now = datetime(2030, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(github_watch, "utc_now", lambda: now)
    monkeypatch.setenv("GITHUB_TOKEN", "inbox-only")
    httpx_mock.add_response(url=f"{ISSUES}/1", status_code=status, **response)
    checks = github_watch.GitHubWatchBatch()
    first = await checks.check("github:example/demo#1", "terminal")
    another = await checks.check("github:example/demo#2", "merged")
    assert first.outcome == another.outcome == "pending"
    assert first.retry_at == another.retry_at == now + timedelta(seconds=delay)
    assert first.observation is another.observation is None
    assert "限流" in another.error
    [request] = httpx_mock.get_requests()
    assert "authorization" not in request.headers


async def test_watch_distinguishes_permission_denial_and_current_terminal_condition(httpx_mock):
    """单条访问受限不推迟其他编号。同一编号不同托付共享一次公开查询，分别判断结果。"""
    httpx_mock.add_response(url=f"{ISSUES}/1", status_code=403, json={"message": "Resource not accessible by integration"})
    httpx_mock.add_response(url=f"{ISSUES}/2", json={"number": 2, "created_at": CREATED, "state": "closed"})
    checks = github_watch.GitHubWatchBatch()
    denied = await checks.check("github:example/demo#1", "terminal")
    closed = await checks.check("github:example/demo#2", "closed")
    impossible = await checks.check("github:example/demo#2", "merged")
    assert denied.outcome == "pending" and denied.retry_at and denied.observation is None
    assert closed.outcome == "matched" and closed.observation["github_status"] == "closed"
    assert impossible.outcome == "failed" and "Issue" in impossible.error
    assert len(httpx_mock.get_requests()) == 2
