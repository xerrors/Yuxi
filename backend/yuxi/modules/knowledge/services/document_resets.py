"""先写入新正文。作业成功时切换正文，撤销旧索引并登记回收任务。"""

from functools import partial
from uuid import uuid4

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.dispatch import dispatch_job, register_job_in_session
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.document_resets import (
    RESET_ACTION_LABELS,
    RESET_JOB_TYPE,
    DocumentResetRepository,
)
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository, PreparedDocument
from yuxi.modules.knowledge.repositories.job_access import (
    lock_managed_library,
    require_idle_library,
)
from yuxi.modules.knowledge.runtime import knowledge_base
from yuxi.modules.knowledge.services import documents
from yuxi.modules.knowledge.utils import resolve_processing_params
from yuxi.shared.errors import InvalidOperationError, OperationFailedError


async def read_markdown_for_edit(kb_id: str, file_id: str) -> dict:
    """返回同一修订的正文和索引状态。没有正文时允许从空稿开始，读取失败时报错。"""
    await documents.require_document_support(kb_id, "编辑 Markdown")
    async with pg_manager.get_async_session_context() as session:
        file = await DocumentResetRepository.lock_target(session, kb_id, file_id, action="save_markdown")
        indexed = await KnowledgeChunkRepository.is_file_indexed(session, file)
    # 正文对象不可变。同一行给出读取地址和修订，MinIO 读取不占用数据库连接。
    content = ""
    if file.markdown_file:
        try:
            content = await documents.read_markdown_from_minio(file.markdown_file)
        except Exception as exc:
            raise OperationFailedError("无法读取现有 Markdown，请恢复解析产物后重试") from exc
    return {
        "content": content,
        "revision": DocumentResetRepository.markdown_revision(file),
        "has_parsed_markdown": bool(file.markdown_file),
        "has_active_chunks": indexed,
    }


async def submit_document_reset(
    kb_id: str,
    file_id: str,
    *,
    action: str,
    operator_id: str,
    params: dict | None = None,
    expected_revision: str | None = None,
    content: str | None = None,
) -> dict:
    """持有知识库锁时检查冲突并登记作业，事务提交后才通知 worker。"""
    if action not in RESET_ACTION_LABELS:
        raise InvalidOperationError("不支持的文档撤销动作")
    if params is not None and not isinstance(params, dict):
        raise InvalidOperationError("解析参数必须是对象")
    if action == "save_markdown" and (not isinstance(expected_revision, str) or not expected_revision or not isinstance(content, str)):
        raise InvalidOperationError("正文和修订必须是字符串")
    async with pg_manager.get_async_session_context() as session:
        await lock_managed_library(session, kb_id, operator_id, lock_directory=True)
        await require_idle_library(session, kb_id)
        file = await DocumentResetRepository.lock_target(session, kb_id, file_id, action=action)
        if action == "save_markdown":
            DocumentResetRepository.require_markdown_revision(file, expected_revision)
        job, _ = await register_job_in_session(
            session,
            name=f"{RESET_ACTION_LABELS[action]} ({file.filename})",
            job_type=RESET_JOB_TYPE,
            payload={
                "kb_id": kb_id,
                "file_id": file_id,
                "generation": int(file.generation),
                "action": action,
                "operator_id": operator_id,
                "params": params or {},
                **({"expected_revision": expected_revision, "content": content} if action == "save_markdown" else {}),
            },
        )
    await dispatch_job(job.id)
    return {"message": f"{RESET_ACTION_LABELS[action]}任务已提交", "status": "queued", "job_id": job.id}


async def run_document_reset(context) -> PreparedDocument:
    """准备待发布的正文和图片。读者仍可使用旧版，直到 finish_document_reset 提交。"""
    payload = context.payload
    _validate_reset_payload(payload)
    action = payload["action"]
    kb_id = payload["kb_id"]
    file_id = payload["file_id"]
    await context.raise_if_cancelled()
    async with pg_manager.get_async_session_context() as session:
        kb, file = await _lock_target(session, payload)

    if action == "clear_index":
        return PreparedDocument(markdown_file=file.markdown_file, image_attempt=file.image_attempt)

    previous_versions = await documents.parse_versions(file, keep_images=action == "save_markdown")
    if action == "clear_parse":
        return PreparedDocument(markdown_file=None, image_attempt=None, retired_parse=previous_versions)

    await context.set_progress(10, f"正在{RESET_ACTION_LABELS[action]}")
    executor = await knowledge_base.get_executor_for_type(kb.kb_type)
    attempt = uuid4().hex
    context.discard_result = partial(executor.discard_attempt, kb_id, file_id, attempt)
    if action == "save_markdown":
        path = await executor.save_markdown_artifact(kb_id, file_id, attempt, payload["content"])
        # 只回收旧正文。空字符串表示没有旧图片，None 会触发旧版图片路径推断。
        previous_markdown = previous_versions.get("markdown")
        return PreparedDocument(
            markdown_file=path,
            image_attempt=previous_versions.get("images", ""),
            retired_parse={"markdown": previous_markdown} if previous_markdown else None,
        )

    params = resolve_processing_params(kb.additional_params, file.processing_params, payload.get("params"))
    meta = {**documents.file_record_to_meta(file), "processing_params": params}
    path = await executor.prepare_markdown(kb_id, file_id, attempt, meta)
    return PreparedDocument(markdown_file=path, image_attempt=attempt, retired_parse=previous_versions, processing_params=params)


async def finish_document_reset(session, job_record, *, result: PreparedDocument) -> dict:
    """worker 持有作业行锁。文件、统计、回收记录和任务成功同事务提交。"""
    payload = job_record.payload
    kb, file = await _lock_target(session, payload)
    files = KnowledgeFileRepository()
    await files.publish_locked_document(session, file, result)
    file.updated_by = payload["operator_id"]
    await files.refresh_locked_stats(session, kb)
    _discard_markdown_content(job_record)
    await session.flush()
    return {
        "kb_id": kb.kb_id,
        "items": [{"file_id": file.file_id, "status": file.status}],
        "processed": 1,
        "succeeded": 1,
        "failed": 0,
    }


async def fail_document_reset(session, job_record, error: str) -> None:
    """升级前的重新解析可能中断在 parsing，仍需释放该作业领取的文件。"""
    await KnowledgeFileRepository.fail_job_processing_in_session(session, job_id=job_record.id, error=error)
    _discard_markdown_content(job_record)


def _validate_reset_payload(payload: object) -> None:
    """worker 重新校验队列里的任务参数，旧作业可能来自其他版本。"""
    if not isinstance(payload, dict):
        raise ValueError("文档撤销任务范围无效")
    action = payload.get("action")
    file_id = payload.get("file_id")
    generation = payload.get("generation")
    valid_action = isinstance(action, str) and action in RESET_ACTION_LABELS
    valid_file = isinstance(file_id, str) and bool(file_id)
    valid_generation = type(generation) is int and generation >= 1
    if not (valid_action and valid_file and valid_generation):
        raise ValueError("文档撤销任务范围无效")
    if not isinstance(payload.get("params", {}), dict):
        raise ValueError("解析参数必须是对象")
    if action == "save_markdown":
        revision = payload.get("expected_revision")
        if not isinstance(revision, str) or not revision or not isinstance(payload.get("content"), str):
            raise ValueError("Markdown 保存内容或修订无效")


async def _lock_target(session, payload):
    """准备前和提交时用同一套账号、文件与修订检查。"""
    kb_id = payload["kb_id"]
    kb = await lock_managed_library(session, kb_id, payload.get("operator_id"), lock_directory=True)
    file = await DocumentResetRepository.lock_target(
        session, kb_id, payload["file_id"], action=payload["action"], generation=payload["generation"]
    )
    if payload["action"] == "save_markdown":
        DocumentResetRepository.require_markdown_revision(file, payload["expected_revision"])
    return kb, file


def _discard_markdown_content(job_record) -> None:
    """只清除已终结的人工正文，保留任务范围和诊断字段。"""
    payload = job_record.payload or {}
    if isinstance(payload, dict) and "content" in payload:
        job_record.payload = {key: value for key, value in payload.items() if key != "content"}
