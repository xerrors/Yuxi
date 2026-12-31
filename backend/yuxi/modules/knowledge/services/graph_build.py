"""登记知识图谱作业，worker 领取后执行。"""

from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.knowledge.graphs.service import GRAPH_CONFIG_KEY, GRAPH_TASK_TYPE
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.knowledge.repositories.bases import KnowledgeBaseRepository
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.repositories.graphs import KnowledgeGraphRepository
from yuxi.modules.knowledge.services.job_submission import submit_knowledge_job
from yuxi.shared.errors import InvalidOperationError, ResourceNotFoundError


async def start_graph_build(kb_id: str, *, operator_id: str) -> BackgroundJobRecord:
    """确认配置已经锁定后登记全库构建任务。"""
    kb = await _require_available_knowledge_base(kb_id)
    if not ((kb.additional_params or {}).get(GRAPH_CONFIG_KEY) or {}).get("locked"):
        raise InvalidOperationError("请先确认并锁定图谱抽取配置")
    payload = {"kb_id": kb_id, "operator_id": operator_id, "action": "build"}
    return await submit_knowledge_job(job_type=GRAPH_TASK_TYPE, name=f"图谱构建 ({kb.name})", payload=payload)


async def clear_file_graph(kb_id: str, file_id: str, *, operator_id: str) -> BackgroundJobRecord:
    """为稳定文件登记图谱撤销任务，所有图谱动作共用知识库唯一准入。"""
    await _require_available_knowledge_base(kb_id)
    file = await KnowledgeFileRepository().get_by_file_id(file_id)
    if file is None or file.kb_id != kb_id:
        raise ResourceNotFoundError("文件不存在或不属于该知识库")
    KnowledgeGraphRepository.require_clearable_file(file)
    return await submit_knowledge_job(
        job_type=GRAPH_TASK_TYPE,
        name=f"清除文件图谱 ({file.filename})",
        payload={
            "kb_id": kb_id,
            "operator_id": operator_id,
            "action": "clear_file",
            "file_id": file_id,
            "generation": int(file.active_generation),
        },
    )


async def reconcile_graph_build(kb_id: str, *, mode: str, operator_id: str) -> BackgroundJobRecord:
    """校验修复范围并登记唯一修复任务，执行方才修改图谱事实。"""
    if mode not in {"failed", "all_vectors"}:
        raise InvalidOperationError("mode 必须是 failed 或 all_vectors")
    kb = await _require_available_knowledge_base(kb_id)
    KnowledgeGraphRepository.require_current_snapshot(kb.graph_status)
    return await submit_knowledge_job(
        job_type=GRAPH_TASK_TYPE,
        name=f"图谱向量索引修复 ({kb.name})",
        payload={"kb_id": kb_id, "operator_id": operator_id, "action": "reconcile", "reconcile_mode": mode},
    )


async def _require_available_knowledge_base(kb_id: str) -> KnowledgeBase:
    """校验知识库能力。作业冲突由提交事务统一检查。"""
    kb = await KnowledgeBaseRepository().get_by_kb_id(kb_id)
    if kb is None:
        raise ResourceNotFoundError(f"知识库 {kb_id} 不存在")
    if kb.kb_type.lower() != "milvus":
        raise InvalidOperationError("仅 Milvus 知识库支持图谱")
    return kb
