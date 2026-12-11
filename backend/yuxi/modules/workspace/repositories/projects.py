"""Project 持久化 Repository。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.workspace.models import Project


class ProjectRepository:
    """读写当前用户的 Project 业务事实。"""

    def __init__(self, db_session: AsyncSession):
        self.db = db_session

    async def add(self, project: Project) -> Project:
        """新增 Project 并 flush。"""
        self.db.add(project)
        await self.db.flush()
        return project

    async def get_for_user(self, project_id: str, uid: str) -> Project | None:
        """按用户读取 Project。"""
        return await self.db.scalar(select(Project).where(Project.id == project_id, Project.uid == str(uid)))

    async def lock_active_for_user(self, project_id: str, uid: str) -> Project | None:
        """锁定当前用户的 active Project。"""
        return await self.db.scalar(
            select(Project)
            .where(
                Project.id == project_id,
                Project.uid == str(uid),
                Project.status == "active",
            )
            .with_for_update()
        )

    async def lock_active_selectable_for_user(self, project_id: str, uid: str) -> Project | None:
        """锁定当前用户可管理的 active selectable Project。"""
        return await self.db.scalar(
            select(Project)
            .where(
                Project.id == project_id,
                Project.uid == str(uid),
                Project.selection_status == "selectable",
                Project.status == "active",
            )
            .with_for_update()
        )

    async def get_by_idempotency_key(self, idempotency_key: str, uid: str) -> Project | None:
        """按用户和幂等键读取 Project。"""
        return await self.db.scalar(select(Project).where(Project.uid == str(uid), Project.idempotency_key == idempotency_key))

    async def list_selectable_for_user(self, uid: str) -> list[Project]:
        """列出用户可选择的 Project。"""
        result = await self.db.execute(
            select(Project)
            .where(
                Project.uid == str(uid),
                Project.selection_status == "selectable",
                Project.status == "active",
            )
            .order_by(Project.updated_at.desc(), Project.id.desc())
        )
        return list(result.scalars().all())

    async def list_bound_workdir_paths_for_user(self, uid: str) -> set[str]:
        """读取全部持久目录绑定，包含软删除项目以避免复用其文件。"""
        result = await self.db.scalars(select(Project.workdir_path).where(Project.uid == str(uid)))
        return set(result.all())

    async def list_history_candidates(self, uid: str) -> list[tuple[Session, str]]:
        """列出可解析实际 Workdir 的普通历史对话。"""
        result = await self.db.execute(
            select(Session, Project.workdir_path)
            .join(Project, (Project.uid == Session.uid) & (Project.id == Session.project_id))
            .where(
                Session.uid == str(uid),
                Session.status == "active",
                Project.status == "active",
            )
            .order_by(Session.updated_at.desc(), Session.id.desc())
        )
        return list(result.all())
