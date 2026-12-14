"""在 Runner 的休眠检查中只使用专用凭据，不装载身份签名私钥。"""

import hashlib
import os
from collections.abc import Callable

import httpx

from yuxi.modules.system.services.options import normalize_option_value


def browser_host_origin() -> str:
    """API 与 Runner 只信任部署指定的同一个服务根地址。"""
    try:
        return normalize_option_value({"key": "ABRIDGE_URL", "type": "origin"}, os.getenv("ABRIDGE_URL", ""))
    except ValueError:
        raise RuntimeError("浏览器宿主服务地址无效") from None


def browser_pause_checks() -> tuple[Callable[[str], bool], ...]:
    """仅为接入托管服务的部署注册。停用新登记后，已有设备仍可操作。"""
    token = os.getenv("ABRIDGE_BROWSER_HOST_TOKEN", "")
    if not token and os.getenv("ABRIDGE_MANAGED_BROWSER_ENABLED") != "true":
        return ()
    origin = browser_host_origin()
    if len(token) < 32 or not origin:
        raise RuntimeError("请为托管浏览器配置宿主认证和服务地址")

    def can_pause(sandbox_id: str) -> bool:
        installation = hashlib.sha256(sandbox_id.encode()).hexdigest()
        response = httpx.post(
            origin + "/api/browser-host/activity",
            headers={"Authorization": "Bearer " + token},
            json={"installation_id": installation},
            timeout=3,
            trust_env=False,
            follow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or type(result.get("busy")) is not bool:
            raise ValueError("浏览器宿主未确认占用状态")
        return not result["busy"]

    return (can_pause,)
