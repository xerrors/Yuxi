"""以发起任务的身份兑换浏览器控制，并完成唯一的 Turn 等待点。"""

import hashlib
import hmac
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal, cast

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.sandbox_browser import (
    BrowserViewGoneError,
    BrowserViewIdentity,
    BrowserViewState,
    control_browser_view,
    read_browser_identity,
)
from yuxi.modules.agents.takeover_payloads import (
    BrowserTakeoverBinding,
    BrowserTakeoverInterrupt,
    BrowserTakeoverState,
    BrowserTakeoverWaitpoint,
)
from yuxi.modules.identity.security import require_configured_jwt_secret
from yuxi.modules.identity.services.public_auth import require_live_takeover_actor
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, ResourceNotFoundError, StateConflictError

REDEMPTION_SECONDS = 300
ACTIVITY_SECONDS = 90
ACTIVITY_REFRESH_SECONDS = 30


@dataclass(frozen=True, slots=True)
class TakeoverTarget:
    """浏览器控制始终绑定一个 Turn 的具体等待点。"""

    turn_id: str
    waitpoint_id: str


@dataclass(frozen=True, slots=True)
class TakeoverViewer:
    """后端查得的会话范围及当前私有控制状态。"""

    scope: ActorScope
    thread_id: str
    target: TakeoverTarget
    browser: BrowserTakeoverState = field(repr=False)
    token: str = field(repr=False)


def takeover_waitpoint(interrupt: BrowserTakeoverInterrupt, run_id: str, turn_id: str | None) -> BrowserTakeoverWaitpoint:
    """每次新发布独立分配等待点，避免同一 Run 交还或过期后复活旧票据。"""
    if turn_id is None:
        raise ValueError("浏览器接管缺少 Turn")
    waitpoint_id = f"wait_{uuid.uuid4().hex}"
    return {
        "id": waitpoint_id,
        "run_id": run_id,
        "kind": "browser_takeover",
        "reason": interrupt["reason"],
        "url": _url(TakeoverTarget(turn_id, waitpoint_id)),
        "expires_at": _now() + REDEMPTION_SECONDS,
        "browser": {"binding": interrupt["browser"], "phase": "requested"},
    }


def describe_browser(identity: BrowserViewIdentity, api_key_id: int | None) -> BrowserTakeoverBinding:
    """固定发起任务的凭据和本次使用的 Cube 实例。"""
    return {
        "api_key_id": api_key_id,
        "sandbox": list(identity.sandbox),
    }


async def authenticated_waitpoint(scope: ActorScope, thread_id: str, turn_id: str, waitpoint: dict | None) -> dict | None:
    """仅在认证响应边界向发起身份交付票据；其他身份和已结束的等待不阻断状态查询。"""
    if not waitpoint or waitpoint.get("kind") != "browser_takeover":
        return waitpoint
    try:
        link = await authorize_takeover(scope, thread_id, TakeoverTarget(turn_id, waitpoint["id"]))
    except PermissionDeniedError:
        return waitpoint
    except StateConflictError as exc:
        if exc.code not in {"browser_takeover_closed", "browser_takeover_expired", "browser_takeover_redeemed"}:
            raise
        return waitpoint
    return {**waitpoint, **link}


async def authorize_takeover(scope: ActorScope, thread_id: str, target: TakeoverTarget) -> dict:
    """仅向发起任务的原身份及其可见终端回送确定性的单次兑换 URL。"""
    async with pg_manager.get_async_session_context() as db:
        repo = AgentTurnRepository(db)
        turn = await repo.get_for_scope(turn_id=target.turn_id, thread_id=thread_id, uid=scope.uid, app_id=scope.app_id)
        await require_live_takeover_actor(db, uid=scope.uid, app_id=scope.app_id, api_key_id=scope.api_key_id)
        waitpoint = _require_waitpoint(turn, target)
        if scope.api_key_id != waitpoint["browser"]["binding"]["api_key_id"]:
            raise PermissionDeniedError("浏览器接管需要发起任务的原身份")
        _require_redeemable(waitpoint)
        if waitpoint["browser"]["phase"] != "requested":
            raise StateConflictError("接管链接已兑换", code="browser_takeover_redeemed")
    return {"url": f"{_url(target)}#ticket={_ticket(target)}", "expires_at": waitpoint["expires_at"]}


async def publish_takeover(
    scope: ActorScope, thread_id: str, turn_id: str, run_id: str, reason: str, binding: BrowserTakeoverBinding
) -> dict:
    """在当前执行上发布接管入口，并把带票据的链接交给发起身份。"""
    async with pg_manager.get_async_session_context() as db:
        repo = AgentTurnRepository(db)
        turn = await repo.get_for_scope(turn_id=turn_id, thread_id=thread_id, uid=scope.uid, app_id=scope.app_id)
        if turn is None:
            raise ResourceNotFoundError("接管请求不存在")
        await repo.acquire_browser_takeover_user_lock(scope.uid)
        turn = await repo.get(turn_id, for_update=True)
        await require_live_takeover_actor(db, uid=scope.uid, app_id=scope.app_id, api_key_id=scope.api_key_id)
        current = turn.waitpoint or {}
        if (
            current.get("kind") == "browser_takeover"
            and current.get("run_id") == run_id
            and current.get("browser", {}).get("phase") in {"requested", "viewing", "returning"}
            and _now() < current.get("expires_at", 0)
        ):
            target = TakeoverTarget(turn_id, current["id"])
            return {"url": f"{_url(target)}#ticket={_ticket(target)}", "expires_at": current["expires_at"]}
        waitpoint = takeover_waitpoint({"kind": "browser_takeover", "reason": reason, "browser": binding}, run_id, turn_id)
        await repo.set_takeover_waitpoint(turn, run_id=run_id, waitpoint=waitpoint)
        target = TakeoverTarget(turn_id, waitpoint["id"])
        return {"url": f"{_url(target)}#ticket={_ticket(target)}", "expires_at": waitpoint["expires_at"]}


async def redeem_takeover(target: TakeoverTarget, ticket: str, viewer_token: str) -> None:
    """只允许一个浏览器兑换。相同浏览器重试可以安全确认上一笔提交。"""
    if not hmac.compare_digest(_ticket(target), ticket):
        raise PermissionDeniedError("请经发起任务的应用确认浏览器接管")
    digest = _hash_token(viewer_token)
    async with pg_manager.get_async_session_context() as db:
        repo = AgentTurnRepository(db)
        turn = await repo.get(target.turn_id)
        _require_waitpoint(turn, target)
        await repo.acquire_browser_takeover_user_lock(turn.uid)
        turn = await repo.get(target.turn_id, for_update=True)
        waitpoint = _require_waitpoint(turn, target)
        browser = waitpoint["browser"]
        scope = _browser_scope(turn, waitpoint)
        await require_live_takeover_actor(db, uid=scope.uid, app_id=scope.app_id, api_key_id=scope.api_key_id)
        if browser["phase"] != "requested":
            if not _matches_viewer_token(browser, digest):
                raise StateConflictError("接管链接已兑换", code="browser_takeover_redeemed")
            return
        _require_redeemable(waitpoint)
        if await repo.has_active_browser_takeover(scope.uid, target.turn_id, active_since=_now() - ACTIVITY_SECONDS):
            raise StateConflictError("该浏览器已有接管会话", code="browser_takeover_busy")
        # 在同一事务登记消费与会话，URL 票据以后不能创建第二个会话。
        _write_browser(turn, {**browser, "phase": "viewing", "viewer_hash": digest, "seen_at": _now()})


async def get_takeover_viewer(target: TakeoverTarget, token: str, *, connection: BrowserViewState | None = None) -> TakeoverViewer:
    """每次观看续租与控制前复核原 Key、当前等待点和浏览器会话。"""
    async with pg_manager.get_async_session_context() as db:
        repo = AgentTurnRepository(db)
        # 续租与交还、重连共用同一行锁，避免用旧快照覆盖已提交的阶段或连接。
        turn = await repo.get(target.turn_id, for_update=True)
        viewer = _viewer_from_turn(turn, target, token)
        if connection:
            _require_connection(viewer, connection.instance_id, connection.connection_id)
        await require_live_takeover_actor(db, uid=viewer.scope.uid, app_id=viewer.scope.app_id, api_key_id=viewer.scope.api_key_id)
        if _is_inactive(viewer.browser):
            return _mark_returned(turn, viewer)
        if _needs_activity_refresh(viewer.browser):
            _write_browser(turn, {**viewer.browser, "seen_at": _now()})
        return viewer


async def authorize_takeover_viewer(viewer: TakeoverViewer, uid: str) -> BrowserViewIdentity:
    """观看和输入只发送给任务最初使用的 Cube 实例。"""
    if uid != viewer.scope.uid:
        raise PermissionDeniedError("浏览器接管身份已改变")
    identity = await read_browser_identity(uid)
    if list(identity.sandbox) != viewer.browser["binding"]["sandbox"]:
        raise BrowserViewGoneError("托管浏览器所在的 Cube 已更换", code="browser_view_changed")
    return identity


async def bind_takeover_connection(viewer: TakeoverViewer, state: BrowserViewState) -> None:
    """发布画面前固定当前连接，旧连接不能继续控制。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(viewer.target.turn_id, for_update=True)
        current = _viewer_from_turn(turn, viewer.target, viewer.token)
        if current.browser["phase"] == "returned":
            raise StateConflictError("控制权已经交还")
        browser: BrowserTakeoverState = {
            **current.browser,
            "connection": [state.instance_id, state.connection_id],
            "seen_at": _now(),
        }
        if browser["phase"] == "returning" and state.mode == "agent":
            browser["phase"] = "returned"
        _write_browser(turn, browser)


async def control_takeover(
    target: TakeoverTarget, token: str, instance_id: str, connection_id: str, action: Literal["status", "takeover", "release"]
) -> BrowserViewState:
    """交还得到来宾确认后，使用原身份恢复同一个 Turn。"""
    viewer = await get_takeover_viewer(target, token)
    if action == "status":
        _require_connection(viewer, instance_id, connection_id)
        return await _control(viewer, instance_id, connection_id, action)

    async with serialize_browser_takeover(viewer.scope.uid):
        viewer = await get_takeover_viewer(target, token)
        if action == "release":
            # 交还不要求连接仍然有效：失效连接由 _release_takeover 收口。
            return await _release_takeover(viewer, instance_id, connection_id)
        _require_connection(viewer, instance_id, connection_id)
        if viewer.browser["phase"] != "viewing":
            raise StateConflictError("正在交还控制权")
        return await _control(viewer, instance_id, connection_id, action)


async def complete_takeover(target: TakeoverTarget, token: str) -> None:
    """确认浏览器已经交还；任务由用户在会话中继续。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(target.turn_id, for_update=True)
        if turn is None:
            raise ResourceNotFoundError("接管请求不存在")
        viewer = _viewer_from_turn(turn, target, token)
        if viewer.browser["phase"] != "returned":
            if not _is_inactive(viewer.browser) and await _holds_human_input(viewer):
                raise StateConflictError("浏览器尚未交还", code="browser_takeover_not_returned")
            _mark_returned(turn, viewer)
        await require_live_takeover_actor(db, uid=viewer.scope.uid, app_id=viewer.scope.app_id, api_key_id=viewer.scope.api_key_id)


@asynccontextmanager
async def serialize_browser_takeover(uid: str) -> AsyncIterator[None]:
    """只持有用户串行锁；阶段写入在独立事务提交，不等待此锁释放。"""
    # 与兑换使用同一锁，防止旧 takeover 在已确认 release 后迟到执行。
    async with pg_manager.get_async_session_context() as db:
        await AgentTurnRepository(db).acquire_browser_takeover_user_lock(uid)
        yield


async def commit_takeover_phase(
    viewer: TakeoverViewer, instance_id: str, connection_id: str, phase: Literal["returning", "returned"]
) -> None:
    """独立提交当前连接的交还阶段；返回后其他事务即可回读。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(viewer.target.turn_id, for_update=True)
        current = _viewer_from_turn(turn, viewer.target, viewer.token)
        _require_connection(current, instance_id, connection_id)
        if current.browser["phase"] != "returned":
            _write_browser(turn, {**current.browser, "phase": phase, "seen_at": _now()})


async def _release_takeover(viewer: TakeoverViewer, instance_id: str, connection_id: str) -> BrowserViewState:
    """先持久化交还意图，使来宾成功但响应中断时可以重试。"""
    if viewer.browser["phase"] != "returned":
        try:
            await _release_to_guest(viewer, instance_id, connection_id)
        except BrowserViewGoneError:
            await _settle_returned(viewer.target, viewer.token)

    await complete_takeover(viewer.target, viewer.token)
    return BrowserViewState(instance_id=instance_id, connection_id=connection_id, mode="agent")


async def _release_to_guest(viewer: TakeoverViewer, instance_id: str, connection_id: str) -> None:
    """按来宾确认推进交还阶段；阶段写入独立提交。"""
    state = await _control(viewer, instance_id, connection_id, "status")
    if state.mode == "human":
        await commit_takeover_phase(viewer, instance_id, connection_id, "returning")
        state = await _control(viewer, instance_id, connection_id, "release")
        if state.mode != "agent":
            raise StateConflictError("浏览器尚未确认交还")
    elif state.mode != "agent" or viewer.browser["phase"] != "returning":
        raise StateConflictError("请先取得浏览器控制权")
    await commit_takeover_phase(viewer, instance_id, connection_id, "returned")


async def _settle_returned(target: TakeoverTarget, token: str) -> None:
    """来宾连接或实例已消失时租约自行失效，直接固定交还结果。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(target.turn_id, for_update=True)
        current = _viewer_from_turn(turn, target, token)
        if current.browser["phase"] != "returned":
            _mark_returned(turn, current)


def _mark_returned(turn, viewer: TakeoverViewer) -> TakeoverViewer:
    """没有人工输入可占用时固定交还结果，并返回更新后的会话。"""
    _write_browser(turn, {**viewer.browser, "phase": "returned", "seen_at": _now()})
    return _viewer_from_turn(turn, viewer.target, viewer.token)


def _write_browser(turn, browser: BrowserTakeoverState) -> None:
    """等待点内的私有浏览器状态只在这里写入。"""
    turn.waitpoint = {**turn.waitpoint, "browser": browser}


async def _holds_human_input(viewer: TakeoverViewer) -> bool:
    """VM 仍在运行时人工输入可能仍被占用，不能仅凭失活收口。"""
    try:
        await read_browser_identity(viewer.scope.uid)
    except BrowserViewGoneError:
        return False
    return True


async def _control(viewer: TakeoverViewer, instance_id: str, connection_id: str, action) -> BrowserViewState:
    """复用来宾输入交接，APP 只替换浏览器授权来源。"""

    async def authorize(uid: str):
        """控制当前等待点固定的 Cube。"""
        return await authorize_takeover_viewer(viewer, uid)

    return await control_browser_view(viewer.scope.uid, instance_id, connection_id, action, authorize=authorize)


def _needs_activity_refresh(browser: BrowserTakeoverState) -> bool:
    """观看续租按间隔写回活动时间，避免每次心跳都更新等待点。"""
    if browser["phase"] not in {"viewing", "returning"}:
        return False
    return browser.get("seen_at", 0) <= _now() - ACTIVITY_REFRESH_SECONDS


def _is_inactive(browser: BrowserTakeoverState) -> bool:
    """没有观看活动时不再占用人工输入门，等待点可以自动交还。"""
    if browser["phase"] not in {"viewing", "returning"}:
        return False
    return browser.get("seen_at", 0) <= _now() - ACTIVITY_SECONDS


def _viewer_from_turn(turn, target: TakeoverTarget, token: str) -> TakeoverViewer:
    """恢复已兑换的接管范围，登录和设备凭据均由服务端复核。"""
    waitpoint = _require_waitpoint(turn, target)
    browser = waitpoint["browser"]
    if not _matches_viewer_token(browser, _hash_token(token)):
        raise PermissionDeniedError("浏览器接管会话无效或已过期")
    return TakeoverViewer(_browser_scope(turn, waitpoint), turn.thread_id, target, browser, token)


def _matches_viewer_token(browser: BrowserTakeoverState, digest: str) -> bool:
    """只匹配首次兑换者的凭据，后续连接可重连。"""
    return hmac.compare_digest(browser.get("viewer_hash", ""), digest)


def _require_connection(viewer: TakeoverViewer, instance_id: str, connection_id: str) -> None:
    """拒绝同一沙盒内相邻或旧的观看连接。"""
    if viewer.browser.get("connection") != [instance_id, connection_id]:
        raise StateConflictError("浏览器查看连接已改变", code="browser_view_changed")


def _require_waitpoint(turn, target: TakeoverTarget) -> BrowserTakeoverWaitpoint:
    """取消、归档后的等待以及相邻 Run 不能用原链接接管。"""
    if turn is None:
        raise ResourceNotFoundError("接管请求不存在")
    waitpoint = turn.waitpoint or {}
    if (
        turn.status in {"cancelling", "cancelled"}
        or waitpoint.get("kind") != "browser_takeover"
        or waitpoint.get("id") != target.waitpoint_id
        or waitpoint.get("run_id") != turn.current_run_id
    ):
        raise StateConflictError("浏览器接管等待已结束", code="browser_takeover_closed")
    return cast(BrowserTakeoverWaitpoint, waitpoint)


def _require_redeemable(waitpoint: BrowserTakeoverWaitpoint) -> None:
    """只有首次兑换受链接期限限制，已兑换会话绑定待处理 Turn。"""
    if _now() >= waitpoint["expires_at"]:
        raise StateConflictError("浏览器接管链接已过期", code="browser_takeover_expired")


def _browser_scope(turn, waitpoint: BrowserTakeoverWaitpoint) -> ActorScope:
    """沿用发起 Run 的用户、APP 范围及原 Key。"""
    return ActorScope(uid=turn.uid, app_id=turn.app_id, api_key_id=waitpoint["browser"]["binding"]["api_key_id"])


def _url(target: TakeoverTarget) -> str:
    """使用部署固定的公开站点来源。"""
    return f"{get_public_url()}/browser-takeover/{target.turn_id}/{target.waitpoint_id}"


def _ticket(target: TakeoverTarget) -> str:
    """确定性派生用途隔离的票据，使 APP 确认请求可安全重试。"""
    intent = f"yuxi:browser-takeover:v1:{target.turn_id}:{target.waitpoint_id}"
    return hmac.digest(require_configured_jwt_secret().encode(), intent.encode(), "sha256").hex()


def _hash_token(token: str) -> str:
    """校验只使用浏览器证明的摘要。"""
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> int:
    """接管窗口以 Unix 秒表达。"""
    return int(utc_now().timestamp())
