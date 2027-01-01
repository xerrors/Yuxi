"""文档处理的文件归属和正文修订。"""

import hashlib
import json

from sqlalchemy import select

from yuxi.modules.knowledge.file_status import FileStatus
from yuxi.modules.knowledge.models import KnowledgeFile
from yuxi.shared.errors import InvalidOperationError, ResourceNotFoundError, StateConflictError

RESET_JOB_TYPE = "knowledge_document_reset"
RESET_ACTION_LABELS = {
    "clear_index": "清除入库数据",
    "clear_parse": "清除解析结果",
    "reparse": "重新解析",
    "save_markdown": "保存 Markdown",
}


class DocumentResetRepository:
    """提交和发布使用相同的文件归属与修订检查。"""

    @staticmethod
    async def lock_target(session, kb_id: str, file_id: str, *, action: str, generation: int | None = None) -> KnowledgeFile:
        """锁住有效文件，提交和发布须指向同一代。"""
        file = await session.scalar(
            select(KnowledgeFile)
            .where(
                KnowledgeFile.kb_id == kb_id,
                KnowledgeFile.file_id == file_id,
                KnowledgeFile.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if file is None:
            raise ResourceNotFoundError("文件不存在或不属于该知识库")
        if file.is_folder:
            raise InvalidOperationError("目录不能撤销文档产物")
        if file.status not in {
            FileStatus.UPLOADED,
            FileStatus.ERROR_PARSING,
            FileStatus.PARSED,
            FileStatus.INDEXED,
            FileStatus.ERROR_INDEXING,
            "done",
            "failed",
        }:
            raise StateConflictError("文件当前状态不能撤销，请等待处理完成")
        if generation is not None and file.generation != generation:
            raise StateConflictError("文件代次已改变，请刷新后重新提交")
        if action == "clear_index" and not file.markdown_file:
            raise InvalidOperationError("文件没有可保留的解析 Markdown")
        if action in {"clear_parse", "reparse"} and not (file.minio_url or file.path):
            raise InvalidOperationError("文件没有可保留的原件")
        return file

    @staticmethod
    def markdown_revision(file: KnowledgeFile) -> str:
        """只认已发布的正文和索引，失败的构建不应让原稿失效。"""
        value = [file.kb_id, file.file_id, file.active_generation, file.markdown_file]
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def require_markdown_revision(file, expected_revision: str) -> None:
        """正文或索引改变后拒绝覆盖。"""
        if expected_revision != DocumentResetRepository.markdown_revision(file):
            raise StateConflictError("Markdown 修订已改变，请重新打开后再编辑")
