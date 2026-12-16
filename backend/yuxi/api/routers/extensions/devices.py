"""设备产品入口；身份与实例管理权限由后端依赖确定。"""

import secrets

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request

from yuxi.api.dependencies.auth import get_required_user, require_product_user
from yuxi.infrastructure.http_disconnect import until_disconnected
from yuxi.infrastructure.runtime_settings import get_secret
from yuxi.modules.abridge.services.devices import personal_devices
from yuxi.modules.abridge.services.personal_browser import (
    BrowserOpen,
    PersonalBrowserStatus,
    authorize_personal_browser,
    personal_browser_status,
    prepare_browser_open,
)
from yuxi.modules.identity.models import User
from yuxi.shared.errors import StateConflictError

devices = APIRouter(prefix="/devices", tags=["devices"])


@devices.get("")
async def list_devices(user=Depends(get_required_user)):
    """返回当前用户获得平台授权的设备。"""
    return await personal_devices(user.uid)


@devices.get("/sandbox-browser", response_model=PersonalBrowserStatus)
async def get_sandbox_browser(user: User = Depends(require_product_user)) -> PersonalBrowserStatus:
    """读取本人沙盒浏览器的授权状态。"""
    return await personal_browser_status(str(user.uid))


@devices.post("/sandbox-browser/authorize", response_model=PersonalBrowserStatus)
async def authorize_sandbox_browser(
    browser_token: str = Body(embed=True, pattern=r"^[0-9a-f]{64}$"),
    user: User = Depends(require_product_user),
) -> PersonalBrowserStatus:
    """仅接受本人对已运行实例的显式授权。"""
    return await authorize_personal_browser(str(user.uid), browser_token=browser_token)


@devices.post("/sandbox-browser/prepare", status_code=204, include_in_schema=False)
async def prepare_hosted_browser(request: Request, body: BrowserOpen, authorization: str = Header(default="")) -> None:
    """专用服务凭据只允许 aBridge 通知已授权的会话打开。"""
    token = get_secret("ABRIDGE_BROWSER_HOST_TOKEN")
    if len(token) < 32 or not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(status_code=403, detail="浏览器宿主认证失败")
    try:
        await until_disconnected(request, prepare_browser_open(body))
    except StateConflictError as exc:
        if exc.code == "sandbox_busy":
            raise HTTPException(status_code=423, detail="请复核授权后重试") from None
        raise
