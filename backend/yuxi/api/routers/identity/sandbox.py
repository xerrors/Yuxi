"""用户环境 Web 设置入口，不能由请求提供另一个 uid。"""

from fastapi import APIRouter, Body, Depends, Request

from yuxi.api.dependencies.auth import get_required_user, require_product_user
from yuxi.infrastructure.http_disconnect import until_disconnected
from yuxi.modules.identity.models import User
from yuxi.modules.sandbox.client import SandboxClient

router = APIRouter(prefix="/user/sandbox", tags=["user"])


@router.get("")
async def get_sandbox(current_user: User = Depends(get_required_user)):
    """只返回当前认证用户的环境与占用。"""
    return await SandboxClient().status(str(current_user.uid))


@router.post("/start")
async def start_sandbox(current_user: User = Depends(require_product_user)):
    """由本人显式创建或恢复持久环境。"""
    return await SandboxClient().start(str(current_user.uid))


@router.post("/rebuild")
async def rebuild_sandbox(
    rebuild_token: str = Body(embed=True, pattern=r"^[0-9a-f]{64}$"), current_user: User = Depends(get_required_user)
):
    """由 Runner 在用户锁内核对重建目标和占用。"""
    return await SandboxClient().rebuild(str(current_user.uid), rebuild_token=rebuild_token)


@router.post("/disk-usage")
async def get_disk_usage(request: Request, current_user: User = Depends(get_required_user)):
    """只查询当前用户的环境，显式执行允许恢复休眠实例。"""
    return await until_disconnected(request, SandboxClient().disk_usage(str(current_user.uid)))
