"""读取当前平台连接可见的设备。"""

from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from yuxi.modules.abridge.config import AbridgeConfig
from yuxi.modules.identity.services.provider import ProviderService
from yuxi.shared.errors import UpstreamError


async def personal_devices(uid: str) -> dict:
    """只读查询设备，未建立平台连接时提示登录，不回退到账户列表或 MCP。"""
    settings = AbridgeConfig.from_env()
    result = {"configured": settings.configured, "management_url": settings.public_origin, "devices": []}
    if not settings.configured:
        return result | {"state": "not_configured"}
    result["management_url"] = settings.public_origin + "/api/auth/oidc/login"
    path = "/api/platform/devices"
    token = await ProviderService.issue_delegation(
        uid, audience=settings.public_origin + path, purpose="abridge-devices-read", scope="devices:read"
    )
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = await client.get(settings.service_origin + path, headers={"Authorization": "Bearer " + token})
        if response.status_code == 401:
            return result | {"state": "login_required"}
        if response.status_code == 404:
            raise UpstreamError("aBridge 缺少只读设备接口，请检查部署地址并升级 Server", code="abridge_unavailable")
        response.raise_for_status()
        parsed = DeviceList.model_validate_json(response.content)
    except (httpx.HTTPError, ValidationError):
        raise UpstreamError("aBridge 暂时不可用，请稍后重试", code="abridge_unavailable") from None
    return result | {"state": "ready", "devices": [device.model_dump() for device in parsed.devices]}


class Device(BaseModel):
    """严格解析设备展示字段，未知字段由边界丢弃。"""

    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    id: str
    name: str
    kind: Literal["computer", "browser"]
    status: Literal["online", "offline"]
    paused: bool
    capabilities: list[str] = Field(default_factory=list)
    platform: str | None
    last_seen: float | None


class DeviceList(BaseModel):
    """平台设备列表的展示契约。"""

    devices: list[Device]
