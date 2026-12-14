"""Public API 凭据验证与 App 终端用户身份解析。"""

import hashlib

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.identity.models import APIKey, User
from yuxi.modules.identity.repositories.api_keys import APIKeyRepository
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.shared.errors import PermissionDeniedError

DEFAULT_END_USER_ID = "__default__"


class PublicIdentityDenied(Exception):
    """凭据不允许声明该终端身份或身份已停用。"""


class InvalidEndUserId(ValueError):
    """调用方声明的终端用户标识不符合约束。"""


async def verify_api_key(key: str, db: AsyncSession) -> tuple[User | None, APIKey | None]:
    """校验凭据有效性及其绑定的产品用户。"""
    key_hash = hashlib.sha256(key.encode()).hexdigest()

    api_key = await APIKeyRepository(db).get_by_hash(key_hash)

    if api_key is None or not api_key.is_valid():
        return None, None

    user = await UserRepository(db).get_by_id(api_key.user_id)
    if user and not user.is_deleted and user.user_kind == "human":
        return user, api_key

    return None, None


async def resolve_public_user(*, owner: User, api_key: APIKey | None, end_user_id: str | None, db: AsyncSession) -> User:
    """按产品凭据或 App 凭据解析资源用户并提交终端身份。"""
    if api_key is None:
        if end_user_id is not None:
            raise PublicIdentityDenied("X-End-User-Id 仅适用于 API Key")
        return owner
    if not api_key.app_id:
        if api_key.access_level not in {"full", "agents"}:
            raise PublicIdentityDenied("该 API Key 无权使用 Agents Public API")
        if end_user_id is not None:
            raise PublicIdentityDenied("本人身份的 Key 不接受 X-End-User-Id")
        return owner

    identity = DEFAULT_END_USER_ID if end_user_id is None else end_user_id
    if not identity or identity != identity.strip() or len(identity) > 128:
        raise InvalidEndUserId("X-End-User-Id 必须为 1 至 128 个无首尾空白的字符")

    user = await UserRepository(db).get_or_create_public_end_user(owner=owner, app_id=api_key.app_id, end_user_id=identity)
    if user.is_deleted:
        raise PublicIdentityDenied("终端用户已停用")
    await db.commit()
    return user


async def require_live_takeover_actor(db: AsyncSession, *, uid: str, app_id: str | None, api_key_id: int | None) -> User:
    """复核可转发接管的原身份；产品登录、APP 具名终端与个人 Key 各自复核。"""
    if app_id:
        return await require_live_app_actor(db, uid=uid, app_id=app_id, api_key_id=api_key_id, named=True)
    actor = await UserRepository(db).get_by_uid(uid)
    if actor is None or actor.user_kind != "human" or actor.is_deleted or actor.is_login_locked():
        raise PermissionDeniedError("所属用户不可用")
    if api_key_id is None:
        return actor
    access = await APIKeyRepository(db).get_accessible(api_key_id=api_key_id, requester_user_id=actor.id, is_superadmin=False)
    key = access.api_key
    if key is None or key.user_id != actor.id or key.app_id is not None or not key.is_valid() or key.access_level not in {"agents", "full"}:
        raise PermissionDeniedError("原个人 API Key 不可用")
    return actor


async def require_live_app_actor(db: AsyncSession, *, uid: str, app_id: str | None, api_key_id: int | None, named: bool = False) -> User:
    """复核长期操作保存的终端身份和原 APP Key。"""
    if not app_id or api_key_id is None:
        raise PermissionDeniedError("需要当前 APP 凭据")
    users = UserRepository(db)
    actor = await users.get_by_uid(uid)
    if (
        actor is None
        or actor.is_deleted
        or actor.is_login_locked()
        or actor.user_kind != "end_user"
        or actor.app_id != app_id
        or (named and actor.end_user_id == DEFAULT_END_USER_ID)
    ):
        raise PermissionDeniedError("APP 终端用户不可用")
    owner = await users.get_by_id(actor.owner_user_id)
    if owner is None or owner.user_kind != "human" or owner.is_deleted or owner.is_login_locked():
        raise PermissionDeniedError("APP 所属用户不可用")
    access = await APIKeyRepository(db).get_accessible(api_key_id=api_key_id, requester_user_id=owner.id, is_superadmin=False)
    key = access.api_key
    if key is None or not key.is_valid() or key.app_id != app_id or key.access_level not in {"agents", "full"}:
        raise PermissionDeniedError("当前 APP Key 不可用")
    return actor
