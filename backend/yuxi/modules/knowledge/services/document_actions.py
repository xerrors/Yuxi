"""知识库文档解析与入库的提交和单文件执行用例。"""

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.dispatch import dispatch_job, register_job_in_session
from yuxi.modules.knowledge.file_status import PENDING_STATUSES, needs_parse_before_index
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.repositories.job_access import (
    DocumentTask,
    find_pending_document_job,
    lock_managed_library,
    require_idle_library,
)
from yuxi.modules.knowledge.services import documents, statistics
from yuxi.modules.knowledge.services.job_submission import submit_knowledge_job
from yuxi.shared.errors import StateConflictError


async def submit_document_action(
    *,
    kb_info: KnowledgeBase,
    file_ids: list[str],
    params: dict,
    operator_id: str,
    action: str,
) -> dict:
    """提交指定文件的解析或入库任务。"""
    label = _action_label(action)
    job = await submit_knowledge_job(
        name=f"文档{label} ({kb_info.name})",
        job_type=f"knowledge_{action}",
        payload={
            "kb_id": kb_info.kb_id,
            "file_ids": file_ids,
            "params": params,
            "operator_id": operator_id,
        },
    )
    return {"message": f"{label}任务已提交", "status": "queued", "job_id": job.id}


async def submit_pending_document_action(
    *,
    kb_info: KnowledgeBase,
    params: dict,
    operator_id: str,
    action: str,
) -> dict:
    """提交按状态全量的解析或入库任务，重复请求复用活动作业。"""
    label = _action_label(action)
    kb_id = kb_info.kb_id
    job_type = f"knowledge_{action}"
    async with pg_manager.get_async_session_context() as session:
        await lock_managed_library(session, kb_id, operator_id, lock_directory=True)
        # 最后一份文件被领取后已不在待办中，仍须返回原任务或报告冲突。
        existing = await find_pending_document_job(session, kb_id, job_type)
        if existing is not None:
            same_operator = existing.payload.get("operator_id") == operator_id
            same_params = existing.payload.get("params") == params
            if existing.cancel_requested or not same_operator or not same_params:
                raise StateConflictError("已有其他处理任务，请等待完成后再操作")
            return {
                "message": f"已有待{label}任务正在执行",
                "status": "queued",
                "job_id": existing.id,
                "queued_count": existing.payload["count"],
            }

        await require_idle_library(session, kb_id)
        count = await KnowledgeFileRepository().count_documents_by_status(session, kb_id, PENDING_STATUSES[action])
        if not count:
            return {"message": f"没有待{label}文档", "status": "success", "queued_count": 0}

        job, _ = await register_job_in_session(
            session,
            name=f"待{label}文档{label} ({kb_info.name})",
            job_type=job_type,
            payload={
                "kb_id": kb_id,
                "scope": "pending",
                "action": action,
                "count": count,
                "params": params,
                "operator_id": operator_id,
            },
        )
    await dispatch_job(job.id)
    return {"message": f"{label}任务已提交", "status": "queued", "job_id": job.id, "queued_count": count}


async def process_file(task: DocumentTask, *, action: str, params: dict | None) -> dict:
    """一个文件只读取一次配置、刷新一次统计。补解析和入库使用同一执行权。"""
    from yuxi.modules.knowledge.runtime import knowledge_base

    config = await knowledge_base.get_kb_config(task.kb_id)
    executor = await knowledge_base.get_executor_for_type(config.kb_type)

    async def execute():
        if action == "parse":
            return await executor.parse_file(task, params=params, additional_params=config.additional_params)
        if action != "index":
            raise ValueError("不支持的文档操作")
        if needs_parse_before_index(await documents.load_file_meta(task.kb_id, task.file_id)):
            await executor.parse_file(task, params=params, additional_params=config.additional_params, recover_missing_markdown=True)
        return await executor.index_file(
            task, params=params, embedding_model_spec=config.embedding_model_spec, additional_params=config.additional_params
        )

    return await statistics.run_with_stats_refresh(task.kb_id, execute())


def _action_label(action: str) -> str:
    return "解析" if action == "parse" else "入库"
