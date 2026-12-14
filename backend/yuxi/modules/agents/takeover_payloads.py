"""Agents 拥有的浏览器接管 JSON 载荷及公开白名单。"""

from typing import Literal, NotRequired, TypedDict

BrowserTakeoverPhase = Literal["requested", "viewing", "returning", "returned"]


class BrowserTakeoverBinding(TypedDict):
    """固定发起任务的凭据与 Cube 代次、实例，不进入公开投影。"""

    api_key_id: int | None
    sandbox: list[int | str]


class BrowserTakeoverState(TypedDict):
    """等待点内的私有状态；连接和观看摘要只在兑换后出现。"""

    binding: BrowserTakeoverBinding
    phase: BrowserTakeoverPhase
    viewer_hash: NotRequired[str]
    connection: NotRequired[list[str]]
    seen_at: NotRequired[int]


class BrowserTakeoverInterrupt(TypedDict):
    """工具 checkpoint 中断及执行层补充的等待信息。"""

    kind: Literal["browser_takeover"]
    reason: str
    browser: BrowserTakeoverBinding
    thread_id: NotRequired[str]
    status: NotRequired[Literal["browser_takeover_required"]]


class BrowserTakeoverWaitpoint(TypedDict):
    """Turn 持久等待点，保持原有 JSON 字段与列表形状。"""

    id: str
    run_id: str
    kind: Literal["browser_takeover"]
    reason: str
    url: str
    expires_at: int
    browser: BrowserTakeoverState


def public_takeover_interrupt(interrupt: dict) -> dict:
    """checkpoint 面板仅公开说明和执行归属，新增私有字段默认不可见。"""
    return {key: interrupt[key] for key in ("kind", "reason", "thread_id", "status", "run_id") if key in interrupt}


def public_takeover_waitpoint(waitpoint: dict) -> dict:
    """等待点只公开操作说明、入口与期限，不暴露绑定或观看凭据。"""
    return {key: waitpoint[key] for key in ("id", "run_id", "kind", "reason", "url", "expires_at")}
