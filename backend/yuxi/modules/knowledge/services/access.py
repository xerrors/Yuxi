"""知识库当前读取权限与调用方选择的交集。"""

from dataclasses import replace
from typing import Any, Literal

from yuxi.modules.identity.models import User
from yuxi.modules.identity.permissions import ResourcePermission, resolve_knowledge_base_permission
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.knowledge.read_models import KnowledgeBaseSummary
from yuxi.modules.knowledge.services import bases
from yuxi.modules.knowledge.utils.security import redact_sensitive_params
from yuxi.shared.errors import PermissionDeniedError, ResourceNotFoundError


async def visible_knowledge_bases(
    uid: str,
    *,
    selection: Literal["all"] | list[str] = "all",
) -> list[dict[str, Any]]:
    """按当前用户权限解析全部或显式选择的知识库摘要。"""
    if selection != "all" and (
        not isinstance(selection, list) or any(not isinstance(kb_id, str) or not kb_id.strip() for kb_id in selection)
    ):
        raise ValueError('知识库选择必须是"all" 或非空字符串组成的列表')
    if not uid or selection == []:
        return []

    summaries = await get_knowledge_bases_by_uid(uid)
    selected_ids = None if selection == "all" else {kb_id.strip() for kb_id in selection}
    return [
        {"kb_id": item.kb_id, "name": item.name, "description": item.description, "kb_type": item.kb_type}
        for item in summaries
        if selected_ids is None or item.kb_id in selected_ids
    ]


async def _current_user(uid: str) -> User | None:
    """重新读取身份，避免入口认证后已经注销的用户继续读取知识库。"""
    from yuxi.infrastructure.postgres.manager import pg_manager
    from yuxi.modules.identity.repositories.users import UserRepository

    async with pg_manager.get_async_session_context() as db:
        user = await UserRepository(db).get_by_uid(uid)
    return user if user and not user.is_deleted else None


async def get_knowledge_bases_by_uid(uid: str) -> list[KnowledgeBaseSummary]:
    """按当前权限过滤列表，向只读用户隐藏连接凭据。"""
    user = await _current_user(uid)
    if user is None:
        return []

    filtered_knowledge_bases: list[KnowledgeBaseSummary] = []
    for knowledge_base in await bases.get_knowledge_bases():
        permission = resolve_knowledge_base_permission(user, knowledge_base)
        if permission == ResourcePermission.NONE:
            continue
        additional_params = knowledge_base.additional_params
        if permission == ResourcePermission.READ:
            additional_params = redact_sensitive_params(additional_params)
        filtered_knowledge_bases.append(
            replace(
                knowledge_base,
                additional_params=additional_params,
                effective_permission=permission,
            )
        )

    return filtered_knowledge_bases


async def require_readable_knowledge_base(uid: str, kb_id: str) -> KnowledgeBase:
    """工作区用同一行判断权限和文件能力，不向普通用户透露库是否存在。"""
    from yuxi.modules.knowledge.repositories.bases import KnowledgeBaseRepository

    user = await _current_user(uid)
    if user is None:
        raise PermissionDeniedError("Access denied")
    kb = await KnowledgeBaseRepository().get_by_kb_id(kb_id)
    if kb is None and user.role == "superadmin":
        raise ResourceNotFoundError(f"知识库 {kb_id} 不存在")
    if kb is None or resolve_knowledge_base_permission(user, kb) == ResourcePermission.NONE:
        raise PermissionDeniedError("Access denied")
    return kb
