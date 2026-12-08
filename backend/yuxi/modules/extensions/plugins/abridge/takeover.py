"""以 APP 终端身份兑换浏览器控制，并完成唯一的 Turn 等待点。"""

import hashlib
import hmac
from dataclasses import dataclass, field
from typing import Literal

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.runtime_settings import get_public_url
from yuxi.modules.agents.repositories.input_receipt import AgentInputReceiptRepository
from yuxi.modules.agents.repositories.turn import AgentTurnRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.extensions.plugins.abridge.browser_view import (
    BrowserViewIdentity,
    BrowserViewState,
    control_browser_view,
    managed_view_identity,
)
from yuxi.modules.extensions.plugins.abridge.managed_browser import managed_view_registration, managed_view_settings
from yuxi.modules.identity.security import require_configured_jwt_secret
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import PermissionDeniedError, ResourceNotFoundError, StateConflictError
from yuxi.shared.hashing import hash_id

REDEMPTION_SECONDS = 300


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
    browser: dict = field(repr=False)
    token: str = field(repr=False)


def takeover_waitpoint(interrupt: dict, run_id: str, turn_id: str | None) -> dict:
    """在 Run 终态事务发布可访问的操作链接和五分钟兑换窗口。"""
    if turn_id is None:
        raise ValueError("浏览器接管缺少 Turn")
    waitpoint_id = hash_id("wait_", run_id, length=64)
    return {
        "id": waitpoint_id,
        "run_id": run_id,
        "kind": "browser_takeover",
        "reason": interrupt["reason"],
        "url": _url(TakeoverTarget(turn_id, waitpoint_id)),
        "expires_at": _now() + REDEMPTION_SECONDS,
        "browser": {"binding": interrupt["browser"], "phase": "requested"},
    }


def describe_browser(identity: BrowserViewIdentity, api_key_id: int) -> dict:
    """仅记录本次接管允许访问的 APP 凭据和绑定版本。"""
    return {
        "api_key_id": api_key_id,
        "sandbox": list(identity.sandbox),
        "device_id": identity.device_id,
        "revision": identity.revision,
        "origin": identity.settings.public_origin,
    }


async def authorize_takeover(scope: ActorScope, thread_id: str, target: TakeoverTarget) -> dict:
    """只向同一 APP 和终端用户的后端回送确定性的单次兑换 URL。"""
    if not scope.app_id or not scope.api_key_id:
        raise PermissionDeniedError("浏览器接管确认需要 APP Key")
    async with pg_manager.get_async_session_context() as db:
        repo = AgentTurnRepository(db)
        turn = await repo.get_for_scope(turn_id=target.turn_id, thread_id=thread_id, uid=scope.uid, app_id=scope.app_id)
        waitpoint = _require_waitpoint(turn, target)
        _require_redeemable(waitpoint)
        if waitpoint["browser"]["phase"] != "requested":
            raise StateConflictError("接管链接已兑换", code="browser_takeover_redeemed")
        await managed_view_registration(db, _browser_scope(turn, waitpoint))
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
        await repo.lock_browser_takeovers(turn.uid)
        turn = await repo.get(target.turn_id, for_update=True)
        waitpoint = _require_waitpoint(turn, target)
        browser = waitpoint["browser"]
        if browser["phase"] != "requested":
            if not _matches_viewer_token(browser, digest):
                raise StateConflictError("接管链接已兑换", code="browser_takeover_redeemed")
            return
        _require_redeemable(waitpoint)
        scope = _browser_scope(turn, waitpoint)
        await managed_view_registration(db, scope)
        if await repo.has_active_browser_takeover(scope.uid, target.turn_id):
            raise StateConflictError("该浏览器已有接管会话", code="browser_takeover_busy")
        # 在同一事务登记消费与会话，URL 票据以后不能创建第二个会话。
        turn.waitpoint = {
            **waitpoint,
            "browser": {**browser, "phase": "viewing", "viewer_hash": digest},
        }


async def get_takeover_viewer(target: TakeoverTarget, token: str, *, connection: BrowserViewState | None = None) -> TakeoverViewer:
    """每次观看续租与控制前复核 APP 凭据、当前等待点和浏览器会话。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(target.turn_id)
        viewer = _viewer_from_turn(turn, target, token)
        if connection:
            _require_connection(viewer, connection.instance_id, connection.connection_id)
        await managed_view_registration(db, viewer.scope)
        return viewer


async def authorize_takeover_viewer(viewer: TakeoverViewer, uid: str, *, expected=None) -> BrowserViewIdentity:
    """观看和输入只发送给最初登记的实例和设备绑定。"""
    if uid != viewer.scope.uid:
        raise PermissionDeniedError("浏览器接管身份已改变")
    identity = await managed_view_identity(viewer.scope)
    if describe_browser(identity, viewer.scope.api_key_id) != viewer.browser["binding"] or (expected is not None and identity != expected):
        raise StateConflictError("托管浏览器绑定已更换", code="browser_view_changed")
    return identity


async def bind_takeover_connection(viewer: TakeoverViewer, state: BrowserViewState) -> None:
    """发布画面前固定当前连接，旧连接不能继续控制。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(viewer.target.turn_id, for_update=True)
        current = _viewer_from_turn(turn, viewer.target, viewer.token)
        if current.browser["phase"] == "returned":
            raise StateConflictError("控制权已经交还")
        browser = {**current.browser, "connection": [state.instance_id, state.connection_id]}
        if browser["phase"] == "returning" and state.mode == "agent":
            browser["phase"] = "returned"
        turn.waitpoint = {**turn.waitpoint, "browser": browser}


async def control_takeover(
    target: TakeoverTarget, token: str, instance_id: str, connection_id: str, action: Literal["status", "takeover", "release"]
) -> BrowserViewState:
    """交还得到来宾确认后，使用原身份恢复同一个 Turn。"""
    viewer = await get_takeover_viewer(target, token)
    _require_connection(viewer, instance_id, connection_id)
    if action == "status":
        return await _control(viewer, instance_id, connection_id, action)

    # 共享每用户接管锁，使之前的 takeover 不会在已确认 release 后迟到执行。
    async with pg_manager.get_async_session_context() as db:
        await AgentTurnRepository(db).lock_browser_takeovers(viewer.scope.uid)
        viewer = await get_takeover_viewer(target, token)
        _require_connection(viewer, instance_id, connection_id)
        if action == "release":
            return await _release_takeover(viewer, instance_id, connection_id)
        if viewer.browser["phase"] != "viewing":
            raise StateConflictError("正在交还控制权")
        return await _control(viewer, instance_id, connection_id, action)


async def complete_takeover(target: TakeoverTarget, token: str) -> None:
    """在已经交还后重试恢复，无需保留原观看连接。"""
    from yuxi.modules.agents.services.turns import resume_turn

    key = f"browser-takeover:{_hash_token(f'{target.waitpoint_id}:{token}')}"
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(target.turn_id)
        if turn is None:
            raise ResourceNotFoundError("接管请求不存在")
        receipt = await AgentInputReceiptRepository(db).get_for_scope(
            uid=turn.uid, app_id=turn.app_id, thread_id=turn.thread_id, idempotency_key=key
        )
        if receipt is not None and receipt.turn_id == target.turn_id and receipt.event_type == "yuxi.session.input.resume":
            return
        viewer = _viewer_from_turn(turn, target, token)
        if viewer.browser["phase"] != "returned":
            raise StateConflictError("浏览器尚未交还", code="browser_takeover_not_returned")
        await managed_view_settings(db, viewer.scope)
        await resume_turn(
            db=db,
            scope=viewer.scope,
            thread_id=viewer.thread_id,
            turn_id=target.turn_id,
            waitpoint_id=target.waitpoint_id,
            idempotency_key=key,
            response={"type": "browser_takeover"},
        )


async def _release_takeover(viewer: TakeoverViewer, instance_id: str, connection_id: str) -> BrowserViewState:
    """先持久化交还意图，使来宾成功但响应中断时可以重试。"""
    if viewer.browser["phase"] != "returned":
        state = await _control(viewer, instance_id, connection_id, "status")
        if state.mode == "human":
            await _record_phase(viewer, instance_id, connection_id, "returning")
            state = await _control(viewer, instance_id, connection_id, "release")
            if state.mode != "agent":
                raise StateConflictError("浏览器尚未确认交还")
        elif state.mode != "agent" or viewer.browser["phase"] != "returning":
            raise StateConflictError("请先取得浏览器控制权")
        await _record_phase(viewer, instance_id, connection_id, "returned")

    await complete_takeover(viewer.target, viewer.token)
    return BrowserViewState(instance_id=instance_id, connection_id=connection_id, mode="agent")


async def _record_phase(viewer: TakeoverViewer, instance_id: str, connection_id: str, phase: Literal["returning", "returned"]) -> None:
    """只更新仍属于相同浏览器连接的交还阶段。"""
    async with pg_manager.get_async_session_context() as db:
        turn = await AgentTurnRepository(db).get(viewer.target.turn_id, for_update=True)
        current = _viewer_from_turn(turn, viewer.target, viewer.token)
        _require_connection(current, instance_id, connection_id)
        if current.browser["phase"] != "returned":
            turn.waitpoint = {**turn.waitpoint, "browser": {**current.browser, "phase": phase}}


async def _control(viewer: TakeoverViewer, instance_id: str, connection_id: str, action) -> BrowserViewState:
    """复用来宾输入交接，APP 只替换浏览器授权来源。"""

    async def authorize(uid: str, *, expected=None):
        """避免把个人设备授权用于 APP 路径。"""
        return await authorize_takeover_viewer(viewer, uid, expected=expected)

    return await control_browser_view(viewer.scope.uid, instance_id, connection_id, action, authorize=authorize)


def _viewer_from_turn(turn, target: TakeoverTarget, token: str) -> TakeoverViewer:
    """恢复已兑换的接管范围，登录和设备凭据均由服务端复核。"""
    waitpoint = _require_waitpoint(turn, target)
    browser = waitpoint["browser"]
    if not _matches_viewer_token(browser, _hash_token(token)):
        raise PermissionDeniedError("浏览器接管会话无效或已过期")
    return TakeoverViewer(_browser_scope(turn, waitpoint), turn.thread_id, target, browser, token)


def _matches_viewer_token(browser: dict, digest: str) -> bool:
    """只匹配首次兑换者的凭据，后续连接可重连。"""
    return hmac.compare_digest(browser.get("viewer_hash", ""), digest)


def _require_connection(viewer: TakeoverViewer, instance_id: str, connection_id: str) -> None:
    """拒绝同一沙盒内相邻或旧的观看连接。"""
    if viewer.browser.get("connection") != [instance_id, connection_id]:
        raise StateConflictError("浏览器查看连接已改变", code="browser_view_changed")


def _require_waitpoint(turn, target: TakeoverTarget) -> dict:
    """取消、归档后的等待以及相邻 Run 不能用原链接接管。"""
    if turn is None:
        raise ResourceNotFoundError("接管请求不存在")
    waitpoint = turn.waitpoint or {}
    if (
        turn.status != "waiting"
        or waitpoint.get("kind") != "browser_takeover"
        or waitpoint.get("id") != target.waitpoint_id
        or waitpoint.get("run_id") != turn.current_run_id
    ):
        raise StateConflictError("浏览器接管等待已结束", code="browser_takeover_closed")
    return waitpoint


def _require_redeemable(waitpoint: dict) -> None:
    """只有首次兑换受链接期限限制，已兑换会话绑定待处理 Turn。"""
    if _now() >= waitpoint["expires_at"]:
        raise StateConflictError("浏览器接管链接已过期", code="browser_takeover_expired")


def _browser_scope(turn, waitpoint: dict) -> ActorScope:
    """沿用发起 Run 的 APP 凭据归属。"""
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
