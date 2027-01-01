"""部门 repository 的事务行为测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.support.sqlite import create_utc_sqlite_engine
from yuxi.infrastructure.postgres.base import Base
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.identity.repositories.departments import DepartmentRepository
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


@pytest_asyncio.fixture()
async def department_session(api_key_derivation_secret):
    """创建包含默认部门和待删除部门的 SQLite 会话。"""
    engine = create_utc_sqlite_engine()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        default_department = Department(name="默认部门")
        deleted_department = Department(name="待删除部门")
        session.add_all([default_department, deleted_department])
        await session.flush()
        user = User(
            username="Department User",
            uid="department_user",
            password_hash="$argon2id$placeholder",
            role="user",
            department_id=deleted_department.id,
        )
        session.add(user)
        await session.flush()
        _secret, key_hash, key_prefix = AuthUtils.derive_api_key("department", user.id)
        api_key = APIKey(
            key_hash=key_hash,
            key_prefix=key_prefix,
            name="department key",
            user_id=user.id,
            department_id=deleted_department.id,
            created_by=str(user.id),
        )
        session.add(api_key)
        await session.commit()
        yield session, default_department, deleted_department, user, api_key
    await engine.dispose()


async def test_delete_department_migrates_users_and_revokes_department_keys(department_session):
    """已加载的成员不能随部门级联删除，部门密钥须保留撤销记录。"""
    session, default_department, deleted_department, user, api_key = department_session
    await session.refresh(deleted_department, ["users"])

    result = await DepartmentRepository(session).delete_and_migrate_users(deleted_department.id, default_id=default_department.id)

    assert result is True
    assert user.department_id == default_department.id
    assert await session.scalar(select(User.department_id).where(User.id == user.id)) == default_department.id
    assert await session.get(Department, deleted_department.id) is None
    await session.refresh(api_key)
    assert api_key.is_enabled is False
    assert api_key.revoked_at is not None
    assert api_key.department_id is None


async def test_delete_department_preserves_previous_revocation(department_session):
    """撤销过的密钥解除部门关联后保留首次撤销时间。"""
    session, default, department, _, key = department_session
    revoked_at = utc_now() - timedelta(days=1)
    key.is_enabled = False
    key.revoked_at = revoked_at
    await session.flush()
    await DepartmentRepository(session).delete_and_migrate_users(department.id, default_id=default.id)
    await session.refresh(key)
    assert key.revoked_at == revoked_at
    assert not key.is_enabled and key.department_id is None


async def test_department_writes_require_callers_transaction(department_session):
    """调用方回滚时，部门、成员归属和已撤销的密钥都要恢复。"""
    session, _, department, user, key = department_session
    department_id, user_id, key_id = department.id, user.id, key.id
    repository = DepartmentRepository(session)
    added = await repository.create({"name": "待回滚"})
    added_id = added.id
    await repository.delete_and_migrate_users(department_id, default_id=1)
    await session.rollback()

    assert await session.get(Department, added_id) is None
    assert (await session.get(Department, 1)).name == "默认部门"
    assert await session.get(Department, department_id) is not None
    assert (await session.get(User, user_id)).department_id == department_id
    persisted_key = await session.get(APIKey, key_id)
    assert persisted_key.is_enabled is True
    assert persisted_key.revoked_at is None
    assert persisted_key.department_id == department_id


class _CountingSession:
    """记录 execute 次数的会话代理，用于守卫聚合查询不随部门数放大。"""

    def __init__(self, session):
        self._session = session
        self.execute_count = 0

    async def execute(self, *args, **kwargs):
        self.execute_count += 1
        return await self._session.execute(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._session, name)


async def test_list_with_user_count_uses_bounded_queries(department_session):
    """一次查询返回所有部门及有效成员数，包括空部门。"""
    session, _default_department, deleted_department, user, _api_key = department_session
    counting = _CountingSession(session)
    departments = await DepartmentRepository(counting).list_with_user_count()
    assert len(departments) == 2
    assert counting.execute_count == 1
    counts = {department["id"]: department["user_count"] for department in departments}
    assert counts[deleted_department.id] == 1
    assert counts[_default_department.id] == 0
