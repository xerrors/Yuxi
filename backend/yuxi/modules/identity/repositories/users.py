"""用户数据访问层 - Repository"""

import json
from datetime import datetime as dt
from typing import Annotated, Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.identity.models import IDENTITY_CHANGE_LOCK_KEY, APIKey, Department, User
from yuxi.shared.datetime import utc_now
from yuxi.shared.hashing import hash_id


class UserRepository:
    """用户读写共用调用方会话，提交和回滚由服务负责。"""

    def __init__(self, db_session: AsyncSession):
        if db_session is None:
            raise RuntimeError("用户仓储需要调用方事务")
        self.db_session = db_session

    async def get_or_create_public_end_user(self, *, owner: User, app_id: str, end_user_id: str) -> User:
        """按 Key 用户、APP 和外部 ID 并发安全地解析终端用户。"""
        query = select(User).where(
            User.owner_user_id == owner.id,
            User.app_id == app_id,
            User.end_user_id == end_user_id,
        )
        existing = await self.db_session.scalar(query)
        if existing is not None:
            return existing

        identity = json.dumps([owner.id, app_id, end_user_id], ensure_ascii=False, separators=(",", ":"))
        uid = hash_id("endusr_", identity, length=64)
        await self.db_session.execute(
            pg_insert(User)
            .values(
                username=uid,
                uid=uid,
                password_hash="!disabled",
                role="user",
                user_kind="end_user",
                owner_user_id=owner.id,
                app_id=app_id,
                end_user_id=end_user_id,
            )
            .on_conflict_do_nothing()
        )
        result = await self.db_session.scalar(query)
        if result is None:
            raise RuntimeError("终端用户 UID 与既有用户冲突")
        return result

    async def get_by_id(self, id: int) -> User | None:
        """根据 ID 获取用户"""
        return await self.db_session.scalar(select(User).where(User.id == id))

    async def is_first_run(self) -> bool:
        """检查系统是否尚未创建用户。"""
        return await self.db_session.scalar(select(User.id).limit(1)) is None

    async def get_active_by_id(self, id: int, *, for_update: bool = False) -> User | None:
        """根据 ID 获取未删除用户。"""
        query = select(User).where(User.id == id, User.is_deleted == 0)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        result = await self.db_session.execute(query)
        return result.scalar_one_or_none()

    async def lock_active_human(self, uid: str) -> User | None:
        """在资源写入事务内刷新并共享锁定当前操作人身份。"""
        return await self.db_session.scalar(
            select(User)
            .where(User.uid == uid, User.is_deleted == 0, User.user_kind == "human")
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )

    async def get_by_uid(self, uid: str) -> User | None:
        """按 UID 重新载入当前身份和权限。"""
        return await self.db_session.scalar(select(User).where(User.uid == uid).execution_options(populate_existing=True))

    async def list_by_uids(self, uids: list[str]) -> list[User]:
        """批量获取指定 uid 的用户。"""
        normalized_uids = sorted({str(uid).strip() for uid in uids if str(uid).strip()})
        if not normalized_uids:
            return []

        result = await self.db_session.execute(select(User).where(User.uid.in_(normalized_uids)))
        return list(result.scalars().all())

    async def get_by_login_identifier(self, identifier: str) -> User | None:
        """按 uid 优先、手机号兜底查找登录用户。"""
        result = await self.db_session.execute(select(User).where(User.uid == identifier))
        user = result.scalar_one_or_none()
        if user is not None:
            return user
        result = await self.db_session.execute(select(User).where(User.phone_number == identifier))
        return result.scalar_one_or_none()

    async def get_by_username(self, username: str, exclude_user_id: int | None = None) -> User | None:
        """按用户名查找用户，可排除指定用户。"""
        query = select(User).where(User.username == username)
        if exclude_user_id is not None:
            query = query.where(User.id != exclude_user_id)
        result = await self.db_session.execute(query)
        return result.scalar_one_or_none()

    async def get_by_phone_excluding(self, phone: str, exclude_user_id: int) -> User | None:
        """按手机号查找除指定用户外的用户。"""
        result = await self.db_session.execute(select(User).where(User.phone_number == phone, User.id != exclude_user_id))
        return result.scalar_one_or_none()

    @staticmethod
    def _user_filters(*, user_kind, department_ids, roles, search, include_uids=None):
        filters = [User.is_deleted == 0]
        if user_kind is not None:
            filters.append(User.user_kind == user_kind)
        if department_ids:
            filters.append(User.department_id.in_(department_ids))
        if roles:
            filters.append(User.role.in_(roles))
        matches = []
        if search:
            matches.extend(field.icontains(search, autoescape=True) for field in (User.username, User.uid, User.phone_number))
        if include_uids:
            matches.append(User.uid.in_(include_uids))
        if matches:
            filters.append(or_(*matches))
        return filters

    @staticmethod
    def _users_with_department(*filters, offset: int, limit: int):
        return (
            select(User, Department.name.label("department_name"))
            .outerjoin(Department, User.department_id == Department.id)
            .where(*filters)
            .order_by(User.id.asc())
            .offset(offset)
            .limit(limit)
        )

    async def list_page_with_department(
        self,
        *,
        offset: int,
        limit: int,
        department_ids: list[int] | None = None,
        roles: list[str] | None = None,
        search: str | None = None,
        user_kind: str | None = "human",
    ) -> tuple[list[tuple[User, str | None]], int]:
        """分页查询有效用户，并返回过滤后的总数。"""
        filters = self._user_filters(user_kind=user_kind, department_ids=department_ids, roles=roles, search=search)
        total = await self.db_session.scalar(select(func.count(User.id)).where(*filters))
        rows = await self.db_session.execute(self._users_with_department(*filters, offset=offset, limit=limit))
        return list(rows.all()), total

    async def list_with_department(
        self,
        *,
        skip: int = 0,
        department_id: int | None = None,
        search: str | None = None,
        include_uids: list[str] | None = None,
        roles: list[str] | None = None,
        limit: int,
    ) -> Annotated[list[tuple[User, str | None]], "可见用户选项，含部门名"]:
        """查询有效真人用户。部门与角色限定范围，关键词匹配与选中账号取并集。"""
        filters = self._user_filters(
            user_kind="human",
            department_ids=[department_id] if department_id is not None else None,
            roles=roles,
            search=search,
            include_uids=include_uids,
        )
        rows = await self.db_session.execute(self._users_with_department(*filters, offset=skip, limit=limit))
        return list(rows.all())

    async def create(self, data: dict[str, Any]) -> User:
        """创建用户"""
        user = User(**data)
        self.db_session.add(user)
        await self.db_session.flush()
        await self.db_session.refresh(user)
        return user

    async def delete_for_admin(self, user: User) -> None:
        """软删除用户并在同一事务中不可恢复地撤销其 API Key。"""
        await self._ensure_deletable_superadmin(user)
        user.is_deleted = 1
        user.deleted_at = utc_now()
        user.username = f"已注销用户-{user.id}"
        user.phone_number = None
        user.password_hash = "DELETED"
        user.avatar = None
        await self._revoke_api_keys(user.id, user.deleted_at)
        await self.db_session.flush()

    async def lock_identity_changes(self, *, shared: bool = False) -> None:
        """多用户授权先取共享锁，身份修改先取独占锁，之后再锁用户行。"""
        if self.db_session.get_bind().dialect.name == "postgresql":
            query = "SELECT pg_advisory_xact_lock_shared(:key)" if shared else "SELECT pg_advisory_xact_lock(:key)"
            await self.db_session.execute(text(query), {"key": IDENTITY_CHANGE_LOCK_KEY})

    async def _ensure_deletable_superadmin(self, user: User) -> None:
        """保留至少一个未删除的系统管理员。"""
        await self.lock_identity_changes()
        if user.role == "superadmin" and not user.is_deleted:
            survivor = await self.db_session.scalar(
                select(User.id)
                .where(
                    User.role == "superadmin",
                    User.is_deleted == 0,
                    User.id != user.id,
                )
                .limit(1)
            )
            if survivor is None:
                raise ValueError("必须至少保留一个有效系统管理员")

    async def exists_by_uid(self, uid: str) -> bool:
        """检查 uid 是否存在"""
        result = await self.db_session.execute(select(User.id).where(User.uid == uid))
        return result.scalar_one_or_none() is not None

    async def exists_by_phone(self, phone: str) -> bool:
        """检查手机号是否存在"""
        result = await self.db_session.execute(select(User.id).where(User.phone_number == phone))
        return result.scalar_one_or_none() is not None

    async def get_all_uids(self) -> list[str]:
        """读取完整身份空间的 UID，供账号创建检查唯一性。"""
        result = await self.db_session.execute(select(User.uid))
        return [uid for (uid,) in result.all()]

    async def _revoke_api_keys(self, user_id: int, revoked_at: dt) -> None:
        """撤销用户的全部 API Key，并保留已有撤销时间。"""

        api_key_result = await self.db_session.execute(select(APIKey).where(APIKey.user_id == user_id))
        for api_key in api_key_result.scalars().all():
            api_key.is_enabled = False
            if api_key.revoked_at is None:
                api_key.revoked_at = revoked_at
