from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.extensions.skills.access import get_manageable_skill_or_raise
from yuxi.modules.extensions.skills.models import Skill
from yuxi.modules.extensions.skills.repository import SkillRepository
from yuxi.modules.extensions.skills.versions import list_skill_versions
from yuxi.modules.identity.models import User


def _lock_flags(db, clause: str) -> list[bool]:
    """检查仓储实际发出的 PostgreSQL 查询是否请求指定行锁。"""
    return [clause in str(call.args[0].compile(dialect=postgresql.dialect())) for call in db.execute.await_args_list]


@pytest.mark.asyncio
async def test_skill_repository_flushes_without_committing() -> None:
    db = Mock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.commit = AsyncMock()

    item = await SkillRepository(db).create(
        slug="demo",
        name="Demo",
        description="demo",
        source_type="upload",
        dir_path="shared/demo",
        share_config={"version": 2, "read_scope": None, "manage_scope": None},
        created_by="user-1",
    )

    db.add.assert_called_once_with(item)
    db.flush.assert_awaited_once()
    db.refresh.assert_awaited_once_with(item)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_version_read_rechecks_permission_on_locked_skill() -> None:
    """初筛通过后绑定 Agent 撤权，历史读取应在共享锁返回时拒绝，不再发出普通查询。"""
    reader = User(uid="reader", role="user")
    visible = Agent(visibility="shared", share_config={"version": 2, "read_scope": {"access_level": "global"}})
    revoked = Agent(visibility="shared", share_config={"version": 2, "read_scope": None})
    db = Mock(execute=AsyncMock(return_value=Mock()))
    db.scalar = AsyncMock(return_value=reader)
    db.execute.return_value.scalar_one_or_none.side_effect = [
        Skill(slug="demo", enabled=True, bound_agent_id=1, bound_agent=agent) for agent in (visible, revoked)
    ]

    with pytest.raises(ValueError, match="不存在或无权访问"):
        await list_skill_versions(db, slug="demo", operator=reader)

    assert _lock_flags(db, "FOR SHARE") == [False, True]


@pytest.mark.asyncio
async def test_skill_content_edit_locks_after_binding_lookup() -> None:
    """编辑内容前先确认绑定关系，再取得独占锁。"""
    owner = User(uid="owner", role="admin")
    skill = Skill(slug="demo", created_by="owner", share_config={"version": 2, "read_scope": None})
    db = Mock(execute=AsyncMock(return_value=Mock()))
    db.scalar = AsyncMock(return_value=owner)
    db.execute.return_value.scalar_one_or_none.return_value = skill

    assert await get_manageable_skill_or_raise(db, owner, "demo") is skill

    assert _lock_flags(db, "FOR UPDATE") == [False, True]
