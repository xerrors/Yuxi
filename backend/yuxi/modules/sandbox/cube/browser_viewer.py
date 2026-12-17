"""Runner 固定个人 VM，在启动时交付独立的观看密钥，后续只通过长连接握手。"""

import hmac
import json
import secrets
from dataclasses import dataclass

import httpx
from websockets.asyncio.client import ClientConnection

from yuxi.modules.sandbox.browser import browser_identity
from yuxi.modules.sandbox.cube.adapter import Environment
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.timeouts import VIEWER_START
from yuxi.shared.errors import StateConflictError, UpstreamError


@dataclass(frozen=True)
class CubeBrowser:
    """保持原 VM 代次和身份，不随重建切换到另一实例。"""

    provider: CubeSandboxProvider
    uid: str
    generation: int
    environment: Environment

    @classmethod
    def current(cls, provider, uid: str) -> "CubeBrowser":
        """从已授权的用户定位当前运行实例。"""
        if not isinstance(provider, CubeSandboxProvider):
            raise StateConflictError("当前沙盒不支持浏览器", code="browser_view_requires_cube")
        return cls(provider, uid, *provider.running_environment(uid))

    @property
    def identity(self) -> str:
        """接管请求只允许连接用户刚才看到的实例。"""
        return browser_identity(self.uid, self.generation, self.environment.sandbox_id)

    def _key(self) -> bytes:
        # 只向浏览器专用账号交付此用途、此代次的派生值，绝不交付 envd 凭据。
        return hmac.digest(self.environment.envd_token.encode(), b"yuxi-viewer-v1:" + self.identity.encode(), "sha256")

    def start(self) -> dict:
        """仅显式启动才交付密钥并允许修复显示通道。"""
        code, output = self.provider.run_guest_program(
            self.uid,
            (self.generation, self.environment.sandbox_id),
            user="yuxi-browser",
            command="/usr/local/bin/python3",
            arguments=["-I", "/opt/yuxi-browser/browser_runtime.py", "start"],
            stdin_data=self._key(),
            timeout=VIEWER_START.execution,
            touch_idle=True,
        )
        if not code:
            try:
                result = json.loads(output)
                if result == {"status": "ready"}:
                    return result
            except (ValueError, RecursionError):
                pass
        raise UpstreamError("沙盒浏览器未确认操作结果", code="browser_view_unavailable")

    def endpoint(self) -> tuple[str, dict[str, str], bytes]:
        """控制面只在接入时查询。私有端点及握手密钥不出 Runner。"""
        try:
            uri, headers = self.provider.adapter.browser_view_endpoint(self.environment)
        except (OSError, ValueError, RuntimeError, httpx.HTTPError):
            raise UpstreamError("沙盒浏览器连接失败", code="browser_view_unavailable") from None
        return uri, headers, self._key()

    def touch(self) -> None:
        """一条条件更新同时确认代次和运行状态，避免读后再写的竞态。"""
        self.provider.touch_running_environment(self.uid, (self.generation, self.environment.sandbox_id))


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
