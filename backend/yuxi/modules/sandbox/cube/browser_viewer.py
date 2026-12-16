"""Runner 固定个人 VM，在启动时交付独立的观看密钥，后续只通过长连接握手。"""

import hmac
import json
import secrets
from dataclasses import dataclass
from typing import Literal

import httpx
from websockets.asyncio.client import ClientConnection

from yuxi.modules.sandbox.browser import browser_identity
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.timeouts import VIEWER_START
from yuxi.shared.errors import StateConflictError, UpstreamError


@dataclass(frozen=True)
class CubeBrowser:
    """保持原 VM 代次和身份，不随重建切换到另一实例。"""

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
        """接管请求只允许连接用户刚才看到的实例。"""
        return browser_identity(self.uid, *self.expected)

    def _key(self, environment) -> bytes:
        # 只向浏览器专用账号交付此用途、此代次的派生值，绝不交付 envd 凭据。
        return hmac.digest(environment.envd_token.encode(), b"yuxi-viewer-v1:" + self.identity.encode(), "sha256")

    def runtime(self, action: Literal["start", "status"]) -> dict:
        """显式启动可以修复显示通道。状态查询不启动或延长空闲时间。"""
        start = action == "start"
        data = self._key(self.provider.running_environment(self.uid, self.expected)) if start else None
        code, output = self.provider.run_guest_program(
            self.uid,
            self.expected[0],
            user="yuxi-browser",
            command="/usr/local/bin/python3",
            arguments=["-I", "/opt/yuxi-browser/browser_runtime.py", action],
            stdin_data=data,
            timeout=VIEWER_START.execution if start else 4,
            touch_idle=start,
        )
        if not code:
            try:
                result = json.loads(output)
                if result == {"status": "ready"} or (not start and result == {"status": "stopped"}):
                    return result
            except (ValueError, RecursionError):
                pass
        raise UpstreamError("沙盒浏览器未确认操作结果", code="browser_view_unavailable")

    def endpoint(self) -> tuple[str, dict[str, str], bytes]:
        """控制面只在接入时查询。私有端点及握手密钥不出 Runner。"""
        environment = self.provider.running_environment(self.uid, self.expected)
        try:
            uri, headers = self.provider.adapter.browser_view_endpoint(environment)
        except (OSError, ValueError, RuntimeError, httpx.HTTPError):
            raise UpstreamError("沙盒浏览器连接失败", code="browser_view_unavailable") from None
        return uri, headers, self._key(environment)

    def touch(self) -> None:
        """一条条件更新同时确认代次和运行状态，避免读后再写的竞态。"""
        with self.provider.repository.connect() as db:
            if not self.provider.repository.touch_running_environment(db, self.uid, self.expected):
                raise StateConflictError("运行环境已更换", code="browser_view_changed")


async def authenticate_viewer(upstream: ClientConnection, key: bytes, writable: bool) -> None:
    """双向随机质询，签名绑定本次连接及模式。未确认对端前不发送画面或输入。"""
    nonce = secrets.token_bytes(32)
    await upstream.send(nonce)
    proof = await upstream.recv()
    if not isinstance(proof, bytes) or len(proof) != 64:
        raise ValueError
    challenge = nonce + proof[:32]
    if not hmac.compare_digest(proof[32:], hmac.digest(key, b"guest" + challenge, "sha256")):
        raise ValueError
    mode = b"w" if writable else b"r"
    await upstream.send(mode + hmac.digest(key, mode + challenge, "sha256"))
