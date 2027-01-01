"""知识库后台写入的提交人和授权检查。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.background_jobs.models import BackgroundJobRecord, JobPermissionDenied
from yuxi.modules.identity.models import User
from yuxi.modules.identity.permissions import ResourcePermission, resolve_knowledge_base_permission
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.knowledge.repositories.directories import DirectoryRepository
from yuxi.shared.errors import InvalidOperationError, ResourceNotFoundError, StateConflictError

type CheckJobOwner = Callable[[], Awaitable[None]]


_WRITE_JOBS = {"knowledge_parse", "knowledge_index", "knowledge_ingest", "knowledge_graph_index", "knowledge_document_reset"}


@dataclass(frozen=True, kw_only=True)
class DocumentTask:
    """单次文档处理的范围和执行者。管理权取自锁定的作业记录。"""

    kb_id: str
    file_id: str
    job_id: str
    worker_id: str

    def __post_init__(self):
        if not self.job_id or not self.worker_id:
            raise ValueError("文档任务缺少作业或执行者")


class FileLeaseLost(asyncio.CancelledError):
    """数据库拒绝了当前写入，执行者可丢弃尚未发布的产物。"""


class CheckGraphAccess(Protocol):
    """图谱构建在外部调用前独立检查，写入后复用当前事务检查。"""

    async def __call__(self, session: AsyncSession | None = None) -> None: ...


def job_file_ids(payload: dict, *, ingest: bool = False) -> list[str]:
    """执行和写入核对同一份文件清单。只有旧导入作业可以从 files 读取标识。"""
    file_ids = payload.get("file_ids")
    if ingest and "file_ids" not in payload:
        files = payload.get("files")
        if not isinstance(files, list) or not all(isinstance(item, dict) for item in files):
            raise ValueError("导入任务的文件范围无效")
        file_ids = [item.get("file_id") for item in files]
    if not isinstance(file_ids, list) or not file_ids or not all(isinstance(file_id, str) and file_id.strip() for file_id in file_ids):
        raise ValueError("文档任务的文件范围无效")
    return file_ids


async def require_idle_library(session: AsyncSession, kb_id: str) -> None:
    """检查当前是否有写任务。登记或删除前，调用方须持有知识库锁再检查。"""
    query = _active_writes(kb_id).with_only_columns(BackgroundJobRecord.id)
    if await session.scalar(query.limit(1)) is not None:
        raise StateConflictError("该知识库有排队或运行中的处理任务，请等待完成后再操作")


async def find_pending_document_job(session: AsyncSession, kb_id: str, job_type: str) -> BackgroundJobRecord | None:
    """只读取同类全量任务，不读取其他作业的文件清单或正文。"""
    jobs = BackgroundJobRecord
    query = _active_writes(kb_id).where(jobs.type == job_type, jobs.payload["scope"].as_string() == "pending")
    return await session.scalar(query.limit(1))


async def require_current_manager(session: AsyncSession, kb_id: str, operator_id: str | None) -> None:
    """长任务在每个执行点读取同一快照，不跨模型调用持有授权锁。"""
    uid = _require_operator(operator_id)
    row = (
        await session.execute(
            select(KnowledgeBase, User)
            .outerjoin(User, (User.uid == uid) & (User.is_deleted == 0) & (User.user_kind == "human"))
            .where(KnowledgeBase.kb_id == kb_id, KnowledgeBase.deleted_at.is_(None))
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise ResourceNotFoundError("知识库不存在")
    kb, user = row
    _check_management(user, kb)
    _require_milvus(kb)


async def lock_managed_library(
    session: AsyncSession, kb_id: str, operator_id: str | None, *, lock_directory: bool = False
) -> KnowledgeBase:
    """写入前锁定知识库和提交账号。修改目录或库统计时先取目录锁。"""
    if lock_directory:
        kb = await DirectoryRepository().lock(session, kb_id)
    else:
        kb = await session.scalar(
            select(KnowledgeBase)
            .where(KnowledgeBase.kb_id == kb_id, KnowledgeBase.deleted_at.is_(None))
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if kb is None:
            raise ResourceNotFoundError("知识库不存在")
    await lock_library_manager(session, kb, operator_id)
    _require_milvus(kb)
    return kb


async def lock_library_manager(session: AsyncSession, kb: KnowledgeBase, operator_id: str | None) -> None:
    """持有库锁后核对账号和管理权，适用于整库删除和文档写入。"""
    user = await UserRepository(session).lock_active_human(_require_operator(operator_id))
    _check_management(user, kb)


def _active_writes(kb_id: str):
    jobs = BackgroundJobRecord
    return select(jobs).where(
        jobs.type.in_(_WRITE_JOBS),
        jobs.status.in_(("pending", "running")),
        jobs.payload["kb_id"].as_string() == kb_id,
    )


def _require_operator(operator_id: str | None) -> str:
    if not isinstance(operator_id, str) or not operator_id.strip():
        raise JobPermissionDenied("任务缺少提交账号，请重新提交。")
    return operator_id


def _check_management(user: User | None, kb: KnowledgeBase) -> None:
    if user is None:
        raise JobPermissionDenied("提交账号已失效，任务已终止。")
    if resolve_knowledge_base_permission(user, kb) != ResourcePermission.MANAGE:
        raise JobPermissionDenied("提交人已无此知识库的管理权，任务已终止。")


def _require_milvus(kb: KnowledgeBase) -> None:
    if kb.kb_type.lower() != "milvus":
        raise InvalidOperationError("仅 Milvus 知识库支持处理文档和图谱")
