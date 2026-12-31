import asyncio
import os
import shutil
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any
from uuid import uuid4

from yuxi.infrastructure.filesystem import await_io
from yuxi.infrastructure.minio import get_minio_client
from yuxi.infrastructure.minio.object_urls import is_minio_url, parse_minio_url
from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.knowledge.chunking.presets import ensure_chunk_defaults_in_additional_params
from yuxi.modules.knowledge.errors import (
    KBEmbeddingModelMissingError,
    KBEmptyChunksError,
    KBIndexingError,
    KBNameConflictError,
    KBNotFoundError,
    KnowledgeBaseException,
)
from yuxi.modules.knowledge.read_models import KnowledgeBaseConfig
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.repositories.job_access import DocumentTask, FileLeaseLost
from yuxi.modules.knowledge.schemas import SearchOutputSchema, SearchResultSchema
from yuxi.modules.knowledge.services import documents
from yuxi.modules.knowledge.utils.kb_utils import build_kb_image_proxy_url, image_prefix, markdown_object_key, markdown_prefix
from yuxi.shared.errors import DomainError

# 执行器和已有适配器共用此入口。只处理业务错误的调用方从 errors 导入。
__all__ = [
    "KBEmbeddingModelMissingError",
    "KBEmptyChunksError",
    "KBIndexingError",
    "KBNameConflictError",
    "KBNotFoundError",
    "KnowledgeBaseException",
    "KnowledgeExecutor",
]


class KnowledgeExecutor(ABC):
    """知识库执行器基类：定义解析、索引、检索、外部阅读与投影清理的契约和共享流程。"""

    kb_type = ""
    name = ""
    description = ""
    requires_embedding_model = True
    supports_documents = True
    supports_document_read = True
    apply_chunk_defaults = True

    def __init__(self, work_dir: str):
        """初始化知识库并确保工作目录存在。"""
        self.work_dir = work_dir
        os.makedirs(work_dir, exist_ok=True)

    # ==== 类型配置契约 ====

    @classmethod
    def get_create_params_config(cls) -> dict[str, Any]:
        """获取创建知识库时的类型特定参数配置。"""
        return {"options": []}

    @classmethod
    def validate_additional_params(cls, additional_params: dict | None) -> dict:
        """校验并规范化类型特定配置。"""
        return dict(additional_params or {})

    @classmethod
    def normalize_additional_params(cls, additional_params: dict | None) -> dict:
        """规范化 additional_params，仅文档型知识库补充分块默认值。"""
        params = cls.validate_additional_params(additional_params)
        if cls.apply_chunk_defaults:
            return ensure_chunk_defaults_in_additional_params(params)
        return params

    # ==== 文件解析与入库 ====

    async def parse_file(
        self,
        task: DocumentTask,
        *,
        params: dict | None = None,
        additional_params: dict[str, Any],
        recover_missing_markdown: bool = False,
    ) -> dict:
        """领取文档后生成独立产物，发布时复核作业、权限和文件归属。"""
        files = KnowledgeFileRepository()
        claimed = await files.claim_processing(
            task, action="parse", params=params, additional_params=additional_params, recover_missing_markdown=recover_missing_markdown
        )
        attempt = uuid4().hex
        publishing = False
        try:
            retired = await documents.parse_versions(claimed)
            path = await self.prepare_markdown(task.kb_id, task.file_id, attempt, documents.file_record_to_meta(claimed))
            publishing = True
            published = await files.publish_markdown(task, path=path, attempt=attempt, retired=retired or None)
        except (Exception, asyncio.CancelledError) as error:
            # 提交回执可能丢失。只回收确定没有发布的尝试，未知结果留给离线核对。
            if not publishing or isinstance(error, (DomainError, FileLeaseLost)):
                await self.discard_attempt(task.kb_id, task.file_id, attempt)
            message = "File parsing was cancelled" if isinstance(error, asyncio.CancelledError) else str(error)
            await files.fail_processing(task, error=message)
            raise
        return documents.file_record_to_meta(published)

    async def prepare_markdown(self, kb_id: str, file_id: str, attempt_id: str, file_meta: dict) -> str:
        """首次解析和重新解析共用独立目录。调用方负责发布正文和图片版本。"""
        from yuxi.modules.documents.service import parse_to_hosted_markdown

        source = documents.original_file_path(file_meta)
        if not source:
            raise ValueError(f"File {file_id} has no valid path in metadata")
        content = await parse_to_hosted_markdown(
            source=source,
            params=dict(file_meta.get("processing_params") or {}),
            image_bucket=get_minio_client().KB_BUCKETS["images"],
            image_prefix=image_prefix(kb_id, file_id, attempt_id),
            url_builder=build_kb_image_proxy_url,
        )
        return await self.save_markdown_artifact(kb_id, file_id, attempt_id, content)

    async def save_markdown_artifact(self, kb_id: str, file_id: str, attempt_id: str, content: str) -> str:
        """将本次尝试的正文写到独立路径，返回对象 URL。"""
        client = get_minio_client()
        key = markdown_object_key(kb_id, file_id, attempt_id)
        result = await await_io(client.aupload_file(bucket_name=client.KB_BUCKETS["parsed"], object_name=key, data=content.encode("utf-8")))
        return result.url

    @staticmethod
    async def discard_attempt(kb_id: str, file_id: str, attempt_id: str) -> None:
        """仅用于明确未发布的本次尝试。异常退出允许留下孤立对象。"""
        client = get_minio_client()
        try:
            await await_io(client.adelete_file(client.KB_BUCKETS["parsed"], markdown_object_key(kb_id, file_id, attempt_id)))
            await await_io(client.adelete_objects_by_prefix(client.KB_BUCKETS["images"], image_prefix(kb_id, file_id, attempt_id)))
        except Exception as exc:
            logger.warning("未发布的解析产物回收失败: kb={} file={} error={}", kb_id, file_id, type(exc).__name__)

    @abstractmethod
    async def index_file(
        self, task: DocumentTask, *, params: dict | None = None, embedding_model_spec: str | None, additional_params: dict[str, Any]
    ) -> dict:
        """由领取作业的执行者发布新索引。"""

    # ==== 文件读取 ====

    async def open_document(
        self,
        kb_id: str,
        file_id: str,
        *,
        config: KnowledgeBaseConfig,
        offset: int = 0,
        limit: int = 800,
    ) -> dict:
        """按本次连接配置打开正文；本地文档复用既有窗口读取。"""
        del config
        return await documents.open_file_content(kb_id, file_id, offset=offset, limit=limit)

    # ==== 检索 ====

    @abstractmethod
    async def aquery(
        self,
        query_text: str,
        kb_id: str,
        *,
        config: KnowledgeBaseConfig,
        **kwargs,
    ) -> list[dict]:
        """异步查询知识库，返回命中的 chunk 字典列表。"""
        pass

    @classmethod
    @abstractmethod
    def get_query_params_config(cls) -> dict:
        """返回知识库类型的查询参数配置（{"type", "options": [{key,label,type,default,options,description,...}]}）。"""
        pass

    @classmethod
    def get_default_query_params(cls) -> dict[str, Any]:
        """从 get_query_params_config 中提取所有参数的默认值，返回 {"options": {...}}"""
        config = cls.get_query_params_config()
        defaults = {}
        for opt in config.get("options", []):
            if "default" in opt:
                defaults[opt["key"]] = opt["default"]
        return {"options": defaults}

    @staticmethod
    def build_search_output(kb_id: str, retrieval_results: Any) -> dict[str, Any] | Any:
        """把检索命中规范化为 SearchOutputSchema；非列表结果原样返回。"""
        if not isinstance(retrieval_results, list):
            return retrieval_results

        results = []
        for index, chunk in enumerate(retrieval_results):
            if not isinstance(chunk, dict):
                continue

            metadata = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
            # 检索元数据不得泄露沙盒与对象存储内部路径。
            metadata = {key: value for key, value in metadata.items() if key not in {"filepath", "parsed_path", "path", "markdown_file"}}
            file_id = metadata.get("file_id") or chunk.get("file_id") or chunk.get("full_doc_id") or ""
            chunk_id = metadata.get("chunk_id") or chunk.get("chunk_id") or chunk.get("id")
            chunk_index = metadata.get("chunk_index")
            if chunk_index is None:
                chunk_index = chunk.get("chunk_index")
            if chunk_index is not None:
                metadata.setdefault("chunk_index", chunk_index)
            for field in ("score", "score_type", "distance", "rerank_score", "highlights"):
                if chunk.get(field) is not None:
                    metadata.setdefault(field, chunk[field])

            results.append(
                SearchResultSchema(
                    id=str(chunk_id or f"{file_id}:{index + 1}"),
                    kb_id=str(kb_id),
                    file_id=str(file_id or ""),
                    content=str(chunk.get("content") or ""),
                    metadata=metadata,
                )
            )

        return SearchOutputSchema(kb_id=str(kb_id), results=results).model_dump()

    # ==== 文件与知识库清理 ====

    @abstractmethod
    async def delete_file_chunks_only(
        self,
        kb_id: str,
        file_id: str,
        generation: int | None = None,
    ) -> None:
        """只回收指定代次的分块和向量。删除整份文件时省略代次。"""

    async def cleanup_file_resources(self, kb_id: str, file_id: str) -> None:
        """删除单个文档拥有的全部解析产物。"""
        client = get_minio_client()
        record = await KnowledgeFileRepository().get_by_file_id(file_id, include_deleted=True)
        if record is not None:
            if record.kb_id != kb_id:
                raise ValueError("File cleanup cannot cross knowledge bases")
            source = record.minio_url or record.path
            if source and is_minio_url(source):
                bucket, key = parse_minio_url(source)
                if bucket != client.KB_BUCKETS["documents"] or not key.startswith(f"{kb_id}/"):
                    raise ValueError("File source is outside the owning knowledge base")
                await client.adelete_file(bucket, key)
        await asyncio.gather(
            client.adelete_objects_by_prefix(client.KB_BUCKETS["images"], image_prefix(kb_id, file_id)),
            client.adelete_objects_by_prefix(client.KB_BUCKETS["parsed"], markdown_prefix(kb_id, file_id)),
            # 旧版预览生成的 PDF 仍随其所属文件清理。
            client.adelete_file(client.KB_BUCKETS["parsed"], f"{kb_id}/preview/{file_id}.pdf"),
        )

    async def cleanup_knowledge_base_resources(self, kb_id: str) -> dict:
        """清除库独占的对象和工作目录。失败时由清理事件保留库和文件墓碑。"""
        if not kb_id or kb_id == ".." or Path(kb_id).name != kb_id or "\\" in kb_id:
            raise ValueError("无效的知识库工作目录")
        minio_client = get_minio_client()
        prefix = f"{kb_id}/"
        cleanup_buckets = {
            minio_client.KB_BUCKETS["parsed"],
            minio_client.KB_BUCKETS["documents"],
            minio_client.KB_BUCKETS["images"],
        }
        cleanup_tasks = [minio_client.adelete_objects_by_prefix(bucket_name, prefix) for bucket_name in cleanup_buckets]
        # 单桶失败或任务取消时，等所有对象删除线程退出再释放投影锁。
        results = await await_io(asyncio.gather(*cleanup_tasks, return_exceptions=True))
        for result in results:
            if isinstance(result, BaseException):
                raise result
        try:
            await await_io(asyncio.to_thread(shutil.rmtree, Path(self.work_dir) / kb_id))
        except FileNotFoundError:
            pass

        return {"message": "删除成功"}
