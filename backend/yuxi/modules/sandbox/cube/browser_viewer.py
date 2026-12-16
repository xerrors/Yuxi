"""固定用户和 VM 代次的原生浏览器操作。来宾地址和票据只在 Runner 内流转。"""

import json
from dataclasses import dataclass
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from yuxi.modules.sandbox.browser import browser_identity
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.timeouts import VIEWER_START
from yuxi.shared.errors import StateConflictError, UpstreamError

_RUNTIME = "/opt/yuxi-browser/browser_runtime.py"
_VIEWER = "/opt/yuxi-browser/browser_view.py"
_GUEST_ID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{32}$")]


class GuestView(BaseModel):
    """来宾的进程和连接身份。只有 connect 可以返回握手票据。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    instance_id: _GUEST_ID
    connection_id: _GUEST_ID
    input_enabled: bool
    token: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{43}$", repr=False, exclude=True)


def _stale_view() -> StateConflictError:
    return StateConflictError("浏览器连接已失效，请重新连接", code="browser_view_changed")


def _upgrade_required() -> StateConflictError:
    return StateConflictError("请联系管理员升级沙盒浏览器组件", code="browser_view_upgrade_required")


@dataclass(frozen=True)
class CubeBrowser:
    """一次请求固定一个运行实例，不隐式切换、创建或唤醒沙盒。"""

    provider: CubeSandboxProvider
    uid: str
    expected: tuple[int, str]

    @classmethod
    def current(cls, provider, uid: str) -> "CubeBrowser":
        """从已授权的用户定位当前运行实例。"""
        if not isinstance(provider, CubeSandboxProvider):
            raise StateConflictError("当前沙盒不支持浏览器", code="browser_view_requires_cube")
        row = provider.repository.registered_sandbox(uid)
        if row is None or row["state"] != "running":
            raise StateConflictError("请先启动沙盒浏览器", code="browser_view_not_ready")
        return cls(provider, uid, (row["generation"], row["sandbox_id"]))

    @property
    def identity(self) -> str:
        """代次摘要让不同 Runner 进程也能在执行前拒绝旧连接。"""
        return browser_identity(self.uid, *self.expected)

    def _call(self, program: str, action: str, payload: dict | None = None) -> dict:
        """只允许镜像内专用账号执行固定 CLI，启动需要生命周期锁。"""
        options = dict(user="yuxi-browser", command="/usr/local/bin/python3", arguments=["-I", program, action])
        try:
            if action == "start":
                code, output = self.provider.run_guest_program(
                    self.uid, self.expected[0], **options, timeout=VIEWER_START.execution, touch_idle=True
                )
            else:
                code, output = self.provider.run_on_running_instance(
                    self.uid,
                    self.expected,
                    **options,
                    timeout=4,
                    stdin_data=json.dumps(payload).encode() + b"\n" if payload else None,
                    touch_idle=bool(payload and payload["action"] in {"connect", "heartbeat"}),
                )
        except UpstreamError:
            # 旧模板缺少专用账号时，进程可能在执行 Python 前失败。
            if action in {"start", "status"} or (payload and payload["action"] == "connect"):
                missing, _ = self.provider.run_on_running_instance(
                    self.uid, self.expected, user="user", command="/usr/bin/test", arguments=["-f", program], timeout=4
                )
                if missing == 1:
                    raise _upgrade_required() from None
            raise
        if code in {2, 127} and not output.strip():
            raise _upgrade_required()
        try:
            value = json.loads(output)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, dict):
            if code == 0:
                return value
            error = value.get("error")
            if isinstance(error, dict):
                reason = error.get("code")
                if reason == "browser_not_started":
                    raise StateConflictError("请先启动沙盒浏览器", code="browser_view_not_ready")
                if reason in ("stale_instance", "stale_connection", "connection_not_found"):
                    raise _stale_view()
        raise UpstreamError("沙盒浏览器未确认操作结果", code="browser_view_unavailable")

    def runtime(self, action: Literal["start", "status"]) -> dict:
        """状态查询不启动浏览器，也不延长空闲时间。"""
        status = self._call(_RUNTIME, action).get("status")
        if status == "ready" or (action == "status" and status == "stopped"):
            return {"status": status}
        raise UpstreamError("未确认沙盒浏览器状态", code="browser_view_unavailable")

    def view(self, action: Literal["connect", "heartbeat", "disconnect", "takeover", "release"], connection_id: str = "") -> GuestView:
        """动作只作用于同一实例、同一进程、同一条已建立的连接。"""
        payload = {"action": action}
        if action != "connect":
            parts = connection_id.split(".")
            if len(parts) != 3 or parts[0] != self.identity or len(parts[1]) != 32 or len(parts[2]) != 32:
                raise _stale_view()
            payload.update(instance_id=parts[1], connection_id=parts[2])
        result = self._call(_VIEWER, "request", payload)
        try:
            view = GuestView.model_validate(result)
        except ValueError:
            raise UpstreamError("沙盒浏览器返回无效连接", code="browser_view_unavailable") from None
        if action == "connect":
            if not view.token or view.input_enabled:
                raise _stale_view()
        elif view.token or view.instance_id != payload["instance_id"] or view.connection_id != payload["connection_id"]:
            raise _stale_view()
        return view

    def public_state(self, view: GuestView) -> dict:
        """只发布当前连接标识和输入开关。"""
        return {"connection_id": f"{self.identity}.{view.instance_id}.{view.connection_id}", "input_enabled": view.input_enabled}

    def endpoint(self) -> tuple[str, dict[str, str]]:
        """私有端点由 Runner 选择，只供内部握手。"""
        environment = self.provider.running_environment(self.uid, self.expected)
        try:
            return self.provider.adapter.browser_view_endpoint(environment)
        except (OSError, ValueError, RuntimeError, httpx.HTTPError):
            raise UpstreamError("沙盒浏览器连接失败", code="browser_view_unavailable") from None
