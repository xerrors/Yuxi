"""处理知识库清理任务。外部资源清理成功后，才在同一事务里登记回执并删除库记录。"""

import re

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.minio import get_minio_client
from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.knowledge.models import KnowledgeProjectionOutbox
from yuxi.modules.knowledge.repositories.projections import claim_cleanup, pending_cleanup_ids, try_projection_cleanup_lock
from yuxi.modules.knowledge.runtime import knowledge_base
from yuxi.modules.knowledge.utils.kb_utils import image_prefix, markdown_object_key
from yuxi.shared.datetime import utc_now


async def process_knowledge_projections(_context: dict | None = None) -> list[str]:
    """每轮只取一批任务。忙碌的库排到队尾，避免挡住其他库的清理任务。"""
    async with pg_manager.get_async_session_context() as session:
        keys = await pending_cleanup_ids(session)
    applied = []
    for event_id in keys:
        async with pg_manager.get_async_session_context() as session:
            event = await claim_cleanup(session, event_id)
            if event is None:
                continue
            if not await try_projection_cleanup_lock(session, event.kb_id):
                event.updated_at = utc_now()
                continue
            try:
                # 回执写入也可能失败。保存点回滚后保留墓碑和待重试记录。
                async with session.begin_nested():
                    await _apply(session, event)
                    event.status = "applied"
                    event.last_error = None
                    event.applied_at = utc_now()
            except Exception as exc:
                event.last_error = type(exc).__name__
                event.updated_at = utc_now()
                logger.error("Knowledge projection failed: event_id={}, error_type={}", event_id, type(exc).__name__)
            else:
                applied.append(event.event_key)
    return applied


async def _apply(session: AsyncSession, event: KnowledgeProjectionOutbox) -> None:
    if event.operation == "knowledge_base_deleted":
        await knowledge_base.cleanup_deleted_knowledge_base(event.kb_id, session=session)
    elif event.operation == "graph_cleanup":
        from yuxi.modules.knowledge.graphs.service import KnowledgeGraphService

        await KnowledgeGraphService().cleanup_stale_graph(event.kb_id, session=session)
    elif event.operation == "parse_cleanup":
        await _remove_retired_parse(event)
    elif event.operation in {"file_deleted", "generation_cleanup"}:
        executor = await knowledge_base.get_cleanup_executor(event.kb_id, session=session)
        if executor is None:
            return
        # 删除文件要清理全部版本。重建索引只能清理事件指定的旧版本。
        generation = event.generation if event.operation == "generation_cleanup" else None
        await executor.delete_file_chunks_only(event.kb_id, event.aggregate_id, generation=generation)
        if event.retired_parse:
            await _remove_retired_parse(event)
        if event.operation == "file_deleted":
            await executor.cleanup_file_resources(event.kb_id, event.aggregate_id)
    else:
        raise ValueError(f"Unknown projection operation: {event.operation}")


async def _remove_retired_parse(event: KnowledgeProjectionOutbox) -> None:
    """只清理已退役的不可变版本。编辑正文不影响保留下来的图片。"""
    client = get_minio_client()
    retired = event.retired_parse
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", value) for value in retired.values()):
        raise ValueError("无效的解析版本")
    if attempt := retired.get("markdown"):
        await client.adelete_file(client.KB_BUCKETS["parsed"], markdown_object_key(event.kb_id, event.aggregate_id, attempt))
    if attempt := retired.get("images"):
        await client.adelete_objects_by_prefix(client.KB_BUCKETS["images"], image_prefix(event.kb_id, event.aggregate_id, attempt))
