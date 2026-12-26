"""Assistant Web 接口。"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.api.dependencies.auth import get_db, get_required_user, get_superadmin_user, require_personal_user, require_product_user
from yuxi.modules.assistant.services import channels as assistant_channels
from yuxi.modules.assistant.services.conversation import list_assistant_timeline
from yuxi.modules.assistant.services.inbox import assistant_inbox, receive_debug_event
from yuxi.modules.assistant.services.inbox_history import InboxHistoryRequest
from yuxi.modules.assistant.services.profile import (
    assistant_navigation,
    assistant_settings,
    assistant_view,
    create_assistant,
    update_assistant,
)
from yuxi.modules.assistant.services.workboard import (
    read_assistant_activity,
    read_assistant_workboard,
)
from yuxi.modules.identity.models import User

router = APIRouter(prefix="/assistant", tags=["assistant"], dependencies=[Depends(require_personal_user)])


class AssistantCreate(BaseModel):
    """创建Assistant的可编辑字段。"""

    model_config = ConfigDict(extra="forbid")
    name: str
    avatar: str | None = None


class AssistantConfigUpdate(BaseModel):
    """沿用普通 Agent 的配置结构。"""

    model_config = ConfigDict(extra="forbid")
    context: dict


class AssistantUpdate(BaseModel):
    """Assistant设置补丁。"""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    icon: str | None = None
    config_json: AssistantConfigUpdate | None = None


class InboxDebugEvent(BaseModel):
    """调试来源由服务端固定，客户端只能提交事件资料。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=12000)

    @field_validator("title", "content")
    @classmethod
    def reject_null_character(cls, value: str) -> str:
        """保留提交的事件原文，拒绝 PostgreSQL 文本无法保存的空字符。"""
        if "\x00" in value:
            raise ValueError("事件文本不能包含空字符（U+0000）")
        return value


@router.get("")
async def get_assistant(user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """读取自己的助理及当前模型状态。"""
    return await assistant_view(db, user.uid)


@router.post("")
async def create_assistant_endpoint(payload: AssistantCreate, user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """创建或恢复自己的唯一助理。"""
    return await create_assistant(db, user=user, name=payload.name, avatar=payload.avatar)


@router.patch("")
async def update_assistant_endpoint(payload: AssistantUpdate, user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """保存助理资料及后续工作的运行配置。"""
    return await update_assistant(db, user=user, updates=payload.model_dump(exclude_unset=True))


@router.get("/navigation")
async def get_assistant_navigation(user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """读取助理导航所需的状态。"""
    return await assistant_navigation(db, user=user)


@router.get("/activity")
async def get_assistant_activity(
    user: User = Depends(get_required_user),
    db: AsyncSession = Depends(get_db),
):
    """按时间倒序读取事项动态。"""
    return await read_assistant_activity(db, uid=user.uid)


@router.get("/settings")
async def get_assistant_settings(user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """按需读取本人助理的可编辑运行配置。"""
    return await assistant_settings(db, user=user)


@router.get("/sessions")
async def get_assistant_sessions(active_only: bool = False, user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """读取自己的委派会话摘要，完整历史继续使用普通会话接口。"""
    from yuxi.modules.assistant.services.profile import assistant_task_summary

    return await assistant_task_summary(db, uid=user.uid, active_only=active_only)


@router.post("/inbox/debug")
async def receive_inbox_debug_event(
    payload: InboxDebugEvent, user: User = Depends(get_superadmin_user), db: AsyncSession = Depends(get_db)
):
    """只接收登录用户自己的调试事件，不等待模型或 worker。"""
    return await receive_debug_event(db, user=user, **payload.model_dump())


@router.get("/inbox")
async def get_assistant_inbox(
    folder: Literal["inbox", "sent"] | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=200, pattern=r"^[^\x00]+$")] = None,
    source: Annotated[str | None, Query(min_length=1, max_length=32, pattern=r"^[^\x00]+$")] = None,
    day: Annotated[str | None, Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")] = None,
    task_id: Annotated[str | None, Query(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")] = None,
    followed: bool = False,
    failed: bool = False,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"^[^\x00]+$")] = None,
    inbox_id: Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"^[^\x00]+$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    user: User = Depends(get_required_user),
    db: AsyncSession = Depends(get_db),
):
    """不指定文件夹时逐封返回收件。邮箱视图按明确回复分组，详情仅含本人参与的往来。"""
    request = InboxHistoryRequest(
        folder=folder,
        q=q,
        source=source,
        day=day,
        task_id=task_id,
        followed=followed,
        failed=failed,
        cursor=cursor,
        inbox_id=inbox_id,
        limit=limit,
    )
    return await assistant_inbox(db, uid=user.uid, request=request)


@router.get("/workboard")
async def get_workboard(user: User = Depends(get_required_user), db: AsyncSession = Depends(get_db)):
    """读取本人事项、进展和关联资源。"""
    return await read_assistant_workboard(db, uid=user.uid)


class _CredentialsRoute(APIRoute):
    """凭据校验失败时剔除 FastAPI 默认错误中的原始请求。"""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validate(request):
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse(status_code=422, content={"detail": "请检查消息渠道和应用凭据格式"})

        return validate


_channel_router = APIRouter(route_class=_CredentialsRoute)


class ChannelRequest(BaseModel):
    """同一用户操作的网络重试复用同一编号。"""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=12, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class ChannelCredentials(ChannelRequest):
    """账号和凭据只允许个人设置页写入。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    account: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    secret: SecretStr = Field(min_length=1, max_length=512)


@_channel_router.get("/channels")
async def channels(user: User = Depends(require_product_user), db: AsyncSession = Depends(get_db)):
    """读取本人的渠道和连接状态。"""
    return {"channels": await assistant_channels.list_bindings(db, user.uid)}


@router.get("/deliveries")
async def assistant_deliveries(
    message_ids: Annotated[list[Annotated[int, Field(gt=0, le=2**31 - 1)]], Query(min_length=1, max_length=100)],
    user: User = Depends(require_product_user),
    db: AsyncSession = Depends(get_db),
):
    """回读本人主对话中明确请求的消息投递状态。"""
    return {"deliveries": await assistant_channels.read_deliveries(db, user.uid, message_ids)}


@router.get("/conversation/{thread_id}")
async def assistant_conversation(
    thread_id: str,
    after: Annotated[str | None, Query(min_length=1, max_length=70, pattern=r"^[^\x00]+$")] = None,
    order: Literal["asc", "desc"] = "desc",
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    refresh_ids: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=70, pattern=r"^[^\x00]+$")]] | None, Query(max_length=100)
    ] = None,
    user: User = Depends(require_product_user),
    db: AsyncSession = Depends(get_db),
):
    """按收件或发布时间读取本人主对话，并回读已显示条目的处理和投递状态。"""
    return await list_assistant_timeline(
        db, uid=user.uid, thread_id=thread_id, after=after, order=order, limit=limit, refresh_ids=refresh_ids
    )


@_channel_router.post("/channels/{provider}")
async def bind_channel(
    provider: str,
    payload: ChannelCredentials,
    user: User = Depends(require_product_user),
    db: AsyncSession = Depends(get_db),
    test_only: bool = False,
):
    """验证应用，绑定成功返回一次性配对指令。"""
    return await assistant_channels.connect(
        db, user.uid, provider, payload.account, payload.secret.get_secret_value(), request_id=payload.request_id, test_only=test_only
    )


@_channel_router.post("/channels/{provider}/pair")
async def renew_channel_pairing(
    provider: str, payload: ChannelRequest, user: User = Depends(require_product_user), db: AsyncSession = Depends(get_db)
):
    """作废上次未使用的配对码。"""
    return await assistant_channels.renew_pairing(db, user.uid, provider, payload.request_id)


@_channel_router.delete("/channels/{provider}")
async def disconnect_channel(provider: str, user: User = Depends(require_product_user), db: AsyncSession = Depends(get_db)):
    """撤销本人的绑定。"""
    await assistant_channels.disconnect(db, user.uid, provider)
    return {"ok": True}


router.include_router(_channel_router)
