"""设备产品入口；身份与实例管理权限由后端依赖确定。"""

import os
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from yuxi.api.dependencies.auth import get_required_user, require_product_user
from yuxi.infrastructure.http_disconnect import until_disconnected
from yuxi.modules.extensions.plugins.abridge.managed_browser import (
    BrowserOpen,
    PersonalBrowserStatus,
    personal_browser_status,
    prepare_browser_open,
    provision_personal_browser,
)
from yuxi.modules.extensions.plugins.abridge.service import personal_devices
from yuxi.modules.identity.models import User
from yuxi.shared.errors import StateConflictError

devices = APIRouter(prefix="/devices", tags=["devices"])


@devices.get("")
async def list_devices(user=Depends(get_required_user)):
    """返回当前用户获得平台授权的设备。"""
    return await personal_devices(user.uid)


@devices.get("/sandbox-browser", response_model=PersonalBrowserStatus)
async def get_sandbox_browser(user: User = Depends(require_product_user)) -> PersonalBrowserStatus:
    """读取本人沙盒浏览器的连接状态。"""
    return await personal_browser_status(str(user.uid))


@devices.post("/sandbox-browser", response_model=PersonalBrowserStatus)
async def connect_sandbox_browser(response: Response, user: User = Depends(require_product_user)) -> PersonalBrowserStatus:
    """首次连接可创建本人 Cube，之后复用原实例。"""
    result = await provision_personal_browser(str(user.uid))
    if result.status == "connecting":
        response.status_code = 202
    return result


@devices.post("/sandbox-browser/prepare", status_code=204, include_in_schema=False)
async def prepare_hosted_browser(request: Request, body: BrowserOpen, authorization: str = Header(default="")) -> None:
    """专用服务凭据只允许 aBridge 通知已授权的会话打开。"""
    token = os.getenv("ABRIDGE_BROWSER_HOST_TOKEN", "")
    if len(token) < 32 or not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(status_code=403, detail="浏览器宿主认证失败")
    try:
        await until_disconnected(request, prepare_browser_open(body))
    except StateConflictError as exc:
        if exc.code == "sandbox_busy":
            raise HTTPException(status_code=423, detail="请复核授权后重试") from None
        raise
