"""在 Runner 的休眠检查中只使用专用凭据，不装载身份签名私钥。"""

from collections.abc import Callable

import httpx

from yuxi.infrastructure.runtime_settings import get_secret
from yuxi.modules.abridge.config import service_origin


def browser_pause_checks() -> tuple[Callable[[str], bool], ...]:
    """有宿主凭据的部署注册休眠检查，异常时保留已有会话。"""
    token = get_secret("ABRIDGE_BROWSER_HOST_TOKEN")
    if not token:
        return ()
    try:
        origin = service_origin()
    except ValueError:
        raise RuntimeError("浏览器宿主服务地址无效") from None
    if len(token) < 32 or not origin:
        raise RuntimeError("请为托管浏览器配置宿主认证和服务地址")

    def can_pause(installation: str) -> bool:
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
