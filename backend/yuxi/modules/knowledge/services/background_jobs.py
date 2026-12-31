"""知识库后台作业 Handler：文档解析、入库与图谱构建的可重建执行，以及失败 attempt 的文件状态收敛。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.models import JobPermissionDenied
from yuxi.modules.knowledge.errors import KBIndexingError
from yuxi.modules.knowledge.file_status import PENDING_STATUSES
from yuxi.modules.knowledge.graphs.service import KnowledgeGraphService
from yuxi.modules.knowledge.repositories.chunks import KnowledgeChunkRepository
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.repositories.graphs import KnowledgeGraphRepository
from yuxi.modules.knowledge.repositories.job_access import DocumentTask, job_file_ids, lock_managed_library, require_current_manager
from yuxi.modules.knowledge.repositories.projections import invalidate_graph
from yuxi.modules.knowledge.services import document_actions
from yuxi.modules.knowledge.services import documents as knowledge_documents

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuxi.modules.background_jobs.models import BackgroundJobRecord
    from yuxi.workers.background_job_context import BackgroundJobContext

DOCUMENT_ACTION_BATCH_SIZE = 500
DOCUMENT_ACTION_RESULT_ITEM_LIMIT = 200


async def run_knowledge_ingest(context: BackgroundJobContext) -> dict:
    """从持久 payload 重建文档添加、解析和可选索引流程。"""
    payload = context.payload
    kb_id = payload["kb_id"]
    file_ids = job_file_ids(payload, ingest=True)
    params = dict(payload.get("params") or {})
    auto_index = bool(params.get("auto_index", False))
    await context.set_progress(5.0, "准备处理文档")
    total = len(file_ids)
    processed_items = []
    parsed = []
    # 先处理整批原件，再对解析成功的文件入库。结果始终保持提交顺序。
    for index, file_id in enumerate(file_ids, 1):
        await context.raise_if_cancelled()
        await context.set_progress(30.0 + index / total * (30.0 if auto_index else 65.0), f"[2/3] 解析文件 {index}/{total}")
        item = await _process_document_file(context, file_id, action="parse", params=None)
        processed_items.append(item)
        if auto_index and item.get("status") == "parsed":
            parsed.append((index - 1, file_id))

    indexing_params = {key: params[key] for key in ("chunk_preset_id", "chunk_parser_config") if params.get(key) is not None}
    for index, (position, file_id) in enumerate(parsed, 1):
        await context.raise_if_cancelled()
        await context.set_progress(60.0 + index / len(parsed) * 35.0, f"[3/3] 入库文件 {index}/{len(parsed)}")
        processed_items[position] = await _process_document_file(context, file_id, action="index", params=indexing_params)

    failed_count = sum(_is_failed_item(item) for item in processed_items)
    summary = _document_result(processed_items, processed=total, failed=failed_count)
    summary.update(kb_id=kb_id, item_type="文件", submitted=total)
    return await _finish_documents(context, "文件处理", summary)


async def run_knowledge_parse(context: BackgroundJobContext) -> dict:
    """解析指定文件或待解析文件。"""
    return await _run_documents(context, action="parse")


async def run_knowledge_index(context: BackgroundJobContext) -> dict:
    """将指定文件或待入库文件写入索引。"""
    return await _run_documents(context, action="index")


async def run_knowledge_graph(context: BackgroundJobContext) -> dict:
    """根据持久 action 重建图谱构建或向量修复任务。"""
    payload = context.payload
    kb_id = payload["kb_id"]
    action = payload.get("action", "build")
    if action not in {"build", "clear_file", "reconcile"}:
        raise ValueError("图谱任务操作无效")
    await context.raise_if_cancelled()
    if action == "clear_file":
        file_id, generation = payload.get("file_id"), payload.get("generation")
        if not isinstance(file_id, str) or not file_id or type(generation) is not int or generation < 1:
            raise ValueError("文件图谱任务范围无效")
        await context.set_progress(5.0, "准备清除文件图谱")
        async with pg_manager.get_async_session_context() as session:
            await require_current_manager(session, kb_id, payload.get("operator_id"))
        return {"kb_id": kb_id, "file_id": file_id, "status": "cleared"}
    if "file_id" in payload or "generation" in payload:
        raise ValueError("旧版单文件图谱任务已停用，请确认范围后重新提交全库任务。")
    mode = payload.get("reconcile_mode", "failed") if action == "reconcile" else None
    if action == "reconcile" and mode not in {"failed", "all_vectors"}:
        raise ValueError("向量修复范围无效")
    await context.set_progress(5.0, "准备修复图谱向量索引" if mode else "准备构建图谱")
    return await KnowledgeGraphService().build_pending_chunks(kb_id, context=context, reconcile_mode=mode)


async def finish_knowledge_graph(session: AsyncSession, job_record: BackgroundJobRecord, result: dict) -> None:
    """作业成功和快照发布共用租约事务。取消后的收尾不能发布，清除文件只撤销快照。"""
    if job_record.cancel_requested:
        return
    payload = job_record.payload
    kb_id = payload["kb_id"]
    kb = await lock_managed_library(session, kb_id, payload.get("operator_id"), lock_directory=True)
    graphs = KnowledgeGraphRepository()
    if payload.get("action") == "clear_file":
        file_id = payload["file_id"]
        await graphs.lock_file_for_clear(session, kb_id, file_id, payload["generation"])
        await KnowledgeChunkRepository().reset_graph_state(session, kb_id, file_id=file_id, clear_extraction_result=True)
        await invalidate_graph(session, kb_id)
    else:
        await graphs.publish_snapshot(session, kb)


async def fail_knowledge_file_job(session: AsyncSession, job_record: BackgroundJobRecord, error: str) -> None:
    """原子收敛仍由失败 Job attempt 拥有的知识文件中间态。"""
    await KnowledgeFileRepository.fail_job_processing_in_session(
        session,
        job_id=job_record.id,
        error=error,
    )


async def _document_batches(payload: dict, action: str):
    """指定文件按请求顺序处理，待办只按当前允许的状态分页。总数仅用于估算进度。"""
    if payload.get("scope") != "pending":
        file_ids = job_file_ids(payload)
        yield file_ids, len(file_ids)
        return

    initial_total = int(payload["count"])
    statuses = PENDING_STATUSES[action]
    after_file_id = None
    while True:
        file_ids = await knowledge_documents.list_document_file_ids_by_statuses(
            payload["kb_id"],
            operator_id=payload.get("operator_id"),
            statuses=statuses,
            after_file_id=after_file_id,
            limit=DOCUMENT_ACTION_BATCH_SIZE,
        )
        if not file_ids:
            return
        yield file_ids, initial_total
        after_file_id = file_ids[-1]


async def _run_documents(context: BackgroundJobContext, *, action: str) -> dict:
    """解析和入库共享进度、计数和有限的文件样本，保留样本范围外的首条公开错误。"""
    params = dict(context.payload.get("params") or {})
    label = "解析" if action == "parse" else "入库"
    await context.set_progress(5.0, f"准备{label}文档")
    processed = failed = 0
    samples = []
    public_error = None
    async for file_ids, initial_total in _document_batches(context.payload, action):
        for file_id in file_ids:
            await context.raise_if_cancelled()
            processed += 1
            total = max(initial_total, processed)
            await context.set_progress(5.0 + processed / total * 90.0, f"正在{label}第 {processed}/{total} 个文档")
            item = await _process_document_file(context, file_id, action=action, params=params)
            if _is_failed_item(item):
                failed += 1
                public_error = public_error or item.get("public_error")
            if len(samples) < DOCUMENT_ACTION_RESULT_ITEM_LIMIT:
                samples.append(item)
    summary = _document_result(samples, processed=processed, failed=failed, public_error=public_error)
    return await _finish_documents(context, label, summary)


async def _finish_documents(context: BackgroundJobContext, label: str, summary: dict) -> dict:
    """即使部分文件失败，也要先保存明细，再让作业报告失败。"""
    await context.raise_if_cancelled()
    await context.set_result(summary)
    message = f"{label}完成" if summary["processed"] else f"没有待{label}文档"
    if failed := summary["failed"]:
        message += f"，失败 {failed} 个"
    await context.set_progress(100.0, message)
    if failed:
        raise RuntimeError(message)
    return summary


async def _process_document_file(context: BackgroundJobContext, file_id: str, *, action: str, params: dict | None) -> dict:
    """单个文件处理失败可继续。作业失去授权时整批终止。"""
    kb_id = context.payload["kb_id"]
    task = DocumentTask(kb_id=kb_id, file_id=file_id, job_id=context.job_id, worker_id=context.worker_id)
    try:
        return await document_actions.process_file(task, action=action, params=params)
    except JobPermissionDenied:
        raise
    except Exception as exc:
        logger.error(
            "Knowledge document failed: job_id={}, kb_id={}, file_id={}, action={}, error_type={}",
            context.job_id,
            kb_id,
            file_id,
            action,
            type(exc).__name__,
        )
        result = {"file_id": file_id, "status": "failed", "error": str(exc)}
        if isinstance(exc, KBIndexingError):
            result["public_error"] = exc.public_message
        return result


def _is_failed_item(item: dict) -> bool:
    """按文件状态或错误字段识别单项失败。"""
    return item.get("status") == "failed" or bool(item.get("error"))


def _document_result(items: list[dict], *, processed: int, failed: int, public_error: str | None = None) -> dict:
    """任务结果保留计数和有限文件引用，文件详情由知识库拥有。"""
    samples = []
    for item in items[:DOCUMENT_ACTION_RESULT_ITEM_LIMIT]:
        sample = {key: item[key] for key in ("file_id", "status", "error", "public_error") if key in item}
        if sample.get("error"):
            sample["error"] = "处理失败，详情请查看文件状态或日志"
        samples.append(sample)
    result = {
        "items": samples,
        "processed": processed,
        "succeeded": processed - failed,
        "failed": failed,
        "outcome": "partial" if failed else "completed",
        "result_truncated": processed > len(samples),
    }
    # 首条可公开的业务提示可能在明细上限之外。分批处理时由调用方保留它，原始异常不进入摘要。
    public_error = public_error or next((item["public_error"] for item in items if item.get("public_error")), None)
    if public_error:
        result["public_error"] = f"文件处理失败（{failed} 个）：{public_error}"
    return result
