"""接管等待点的交还收口：连接失效、观看失活与 VM 停止都视为已交还。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from yuxi.modules.agents.services import browser_takeover as takeover
from yuxi.modules.agents.services.sandbox_browser import BrowserViewGoneError
from yuxi.shared.errors import StateConflictError, UpstreamError

TOKEN = "a" * 64
TARGET = takeover.TakeoverTarget("turn-one", "wait-one")


@pytest.fixture
def session(monkeypatch):
    """只替换持久层与来宾调用，等待点状态由测试直接给出。"""

    def waitpoint(phase="viewing", seen_at=None, connection=("instance-one", "connection-one")):
        return {
            "id": TARGET.waitpoint_id,
            "run_id": "run-one",
            "kind": "browser_takeover",
            "reason": "需要登录",
            "url": "https://yuxi.test/browser-takeover/turn-one/wait-one",
            "expires_at": takeover._now() + 300,
            "browser": {
                "binding": {"api_key_id": 7, "sandbox": [3, "cube-one"]},
                "phase": phase,
                "viewer_hash": takeover._hash_token(TOKEN),
                "connection": list(connection),
                "seen_at": takeover._now() if seen_at is None else seen_at,
            },
        }

    turn = SimpleNamespace(
        id=TARGET.turn_id,
        thread_id="thread-one",
        uid="owner",
        app_id="app-one",
        status="completed",
        current_run_id="run-one",
        waitpoint=waitpoint(),
    )

    class Repository:
        def __init__(self, db):
            self.db = db

        async def get(self, turn_id, for_update=False):
            return turn

        async def acquire_browser_takeover_user_lock(self, uid):
            return None

    @asynccontextmanager
    async def database():
        yield None

    monkeypatch.setattr(takeover.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(takeover, "AgentTurnRepository", Repository)
    monkeypatch.setattr(takeover, "require_live_takeover_actor", AsyncMock())
    monkeypatch.setattr(takeover, "read_browser_identity", AsyncMock(return_value=SimpleNamespace(sandbox=(3, "cube-one"))))
    monkeypatch.setattr(takeover, "_control", AsyncMock(return_value=takeover.BrowserViewState(
        instance_id="instance-one", connection_id="connection-one", mode="human"
    )))
    return SimpleNamespace(turn=turn, waitpoint=waitpoint, control=takeover._control)


@pytest.mark.asyncio
async def test_release_settles_when_the_guest_connection_is_gone(session):
    """来宾连接已失效时租约自行过期，交还直接收口。"""
    session.control.side_effect = BrowserViewGoneError("浏览器查看连接已失效", code="browser_view_changed")

    state = await takeover.control_takeover(TARGET, TOKEN, "instance-one", "connection-one", "release")

    assert state.mode == "agent"
    assert session.turn.waitpoint["browser"]["phase"] == "returned"


@pytest.mark.asyncio
async def test_release_keeps_retrying_when_the_guest_is_only_unavailable(session):
    """来宾暂时不可用不等于交还，仍需重试。"""
    session.control.side_effect = UpstreamError("浏览器查看服务暂时不可用", code="browser_view_unavailable")

    with pytest.raises(UpstreamError):
        await takeover.control_takeover(TARGET, TOKEN, "instance-one", "connection-one", "release")

    assert session.turn.waitpoint["browser"]["phase"] == "viewing"


@pytest.mark.asyncio
async def test_release_still_needs_the_recorded_connection_for_takeover(session):
    """接管输入仍只发给等待点固定的连接。"""
    with pytest.raises(StateConflictError, match="查看连接已改变"):
        await takeover.control_takeover(TARGET, TOKEN, "instance-two", "connection-two", "takeover")

    session.control.assert_not_awaited()


@pytest.mark.asyncio
async def test_complete_settles_after_the_viewer_went_inactive(session):
    """观看失活后不再占用人工输入，等待点自动交还。"""
    session.turn.waitpoint = session.waitpoint(seen_at=takeover._now() - takeover.ACTIVITY_SECONDS - 1)

    await takeover.complete_takeover(TARGET, TOKEN)

    assert session.turn.waitpoint["browser"]["phase"] == "returned"


@pytest.mark.asyncio
async def test_complete_rejects_a_live_viewer(session):
    """仍在观看时 complete 不能代替交还。"""
    with pytest.raises(StateConflictError) as raised:
        await takeover.complete_takeover(TARGET, TOKEN)

    assert raised.value.code == "browser_takeover_not_returned"
    assert session.turn.waitpoint["browser"]["phase"] == "viewing"


@pytest.mark.asyncio
async def test_complete_settles_when_the_sandbox_stopped(session, monkeypatch):
    """VM 已停止时不存在人工输入，即使刚刚观看过也视为交还。"""
    monkeypatch.setattr(
        takeover, "read_browser_identity", AsyncMock(side_effect=BrowserViewGoneError("请先连接", code="browser_view_not_ready"))
    )

    await takeover.complete_takeover(TARGET, TOKEN)

    assert session.turn.waitpoint["browser"]["phase"] == "returned"


@pytest.mark.asyncio
async def test_viewer_lookup_returns_an_inactive_session(session):
    """失活会话在下次查询时直接固定为已交还。"""
    session.turn.waitpoint = session.waitpoint(seen_at=takeover._now() - takeover.ACTIVITY_SECONDS - 1)

    viewer = await takeover.get_takeover_viewer(TARGET, TOKEN)

    assert viewer.browser["phase"] == "returned"
    assert session.turn.waitpoint["browser"]["phase"] == "returned"
