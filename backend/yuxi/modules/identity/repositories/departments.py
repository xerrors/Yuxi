"""部门数据访问层。"""

from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.shared.datetime import utc_now

DEFAULT_DEPARTMENT_ID = 1


class DepartmentRepository:
    """部门读写共用调用方会话，提交和回滚由服务负责。"""

    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session

    async def get_by_id(self, id: int) -> Department | None:
        """根据 ID 获取部门。"""
        return await self.db_session.scalar(select(Department).where(Department.id == id))

    async def get_name_by_id(self, id: int) -> str | None:
        """根据 ID 获取部门名称。"""
        return await self.db_session.scalar(select(Department.name).where(Department.id == id))

    async def get_default_id(self) -> int | None:
        """默认部门可以改名。旧库缺少固定 ID 时沿用原名称查找。"""
        fixed_id = Department.id == DEFAULT_DEPARTMENT_ID
        return await self.db_session.scalar(
            select(Department.id).where(fixed_id | (Department.name == "默认部门")).order_by(fixed_id.desc()).limit(1)
        )

    async def get_by_name(self, name: str) -> Department | None:
        """根据唯一名称获取部门。"""
        return await self.db_session.scalar(select(Department).where(Department.name == name))

    async def list_with_user_count(self) -> list[dict[str, Any]]:
        """按部门汇总有效用户数，避免逐个部门查询。"""
        rows = await self.db_session.execute(
            select(Department, func.count(User.id))
            .outerjoin(User, (User.department_id == Department.id) & (User.is_deleted == 0))
            .group_by(Department.id)
            .order_by(Department.created_at.desc())
        )
        return [{**department.to_dict(), "user_count": count} for department, count in rows]

    async def create(self, data: dict[str, Any]) -> Department:
        """创建部门。"""
        department = Department(**data)
        self.db_session.add(department)
        await self.db_session.flush()
        await self.db_session.refresh(department)
        return department

    async def delete_and_migrate_users(self, id: int, *, default_id: int) -> bool:
        """迁移所有成员、撤销部门密钥，返回部门是否删除成功。"""
        await self.db_session.execute(update(User).where(User.department_id == id).values(department_id=default_id))
        await self.db_session.execute(
            update(APIKey)
            .where(APIKey.department_id == id)
            .values(is_enabled=False, revoked_at=func.coalesce(APIKey.revoked_at, utc_now()), department_id=None)
        )
        # 直接删除部门行，避免 ORM 根据已加载的旧成员列表级联删除迁出的用户。
        deleted_id = await self.db_session.scalar(delete(Department).where(Department.id == id).returning(Department.id))
        return deleted_id is not None

    async def count_users(self, id: int) -> int:
        """统计未删除的部门用户。"""
        return await self.db_session.scalar(select(func.count(User.id)).where(User.department_id == id, User.is_deleted == 0)) or 0
