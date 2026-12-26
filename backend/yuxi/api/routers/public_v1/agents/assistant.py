"""网页与移动客户端访问本人的助理主会话。"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.api.dependencies.auth import get_db, require_personal_user
from yuxi.api.routers.public_v1.agents.responses import PUBLIC_ERRORS
from yuxi.modules.assistant.services.profile import assistant_view, create_assistant, require_assistant_main_session
from yuxi.modules.identity.models import User

router = APIRouter(responses=PUBLIC_ERRORS)


class AssistantSession(BaseModel):
    """公开发现只提供对话所需的身份。"""

    thread_id: str
    name: str


class AssistantConnection(BaseModel):
    """助理主会话及模型可用状态。"""

    assistant: AssistantSession | None
    model_available: bool
    model_error: str | None


async def require_owned_assistant_session(
    session_id: str, user: User = Depends(require_personal_user), db: AsyncSession = Depends(get_db)
) -> None:
    """在命令和读取进入通用会话实现前核对助理绑定。"""
    await require_assistant_main_session(db, uid=user.uid, thread_id=session_id)


assistant_session_router = APIRouter(
    prefix="/me/assistant",
    tags=["assistant-public-v1"],
    dependencies=[Depends(require_owned_assistant_session)],
    responses=PUBLIC_ERRORS,
)


@router.get("/me/assistant", response_model=AssistantConnection, summary="读取本人的助理主会话")
async def get_public_assistant(user: User = Depends(require_personal_user), db: AsyncSession = Depends(get_db)):
    """使用本人 API Key 或产品登录发现主会话，沿用 Public Session 协议对话。"""
    return await assistant_view(db, user.uid)


@router.put("/me/assistant", response_model=AssistantConnection, summary="确保本人的助理主会话存在")
async def ensure_public_assistant(user: User = Depends(require_personal_user), db: AsyncSession = Depends(get_db)):
    """首次连接可用默认名称创建助理，重试返回同一个主会话。"""
    return await create_assistant(db, user=user, name="助理", avatar=None)
