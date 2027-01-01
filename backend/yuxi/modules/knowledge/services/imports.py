"""校验并转存原件，登记文件和导入回执，事务提交后投递作业。"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from yuxi.infrastructure.filesystem import await_io
from yuxi.infrastructure.minio.client import MinIOClient, get_minio_client
from yuxi.infrastructure.minio.object_urls import is_minio_url, parse_minio_url
from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.background_jobs.dispatch import dispatch_job, register_job_in_session
from yuxi.modules.knowledge.file_status import PARSE_CLAIM_STATUSES, FileStatus
from yuxi.modules.knowledge.models import KnowledgeFile, KnowledgeImport
from yuxi.modules.knowledge.names import MAX_IMPORT_ITEMS, normalize_name, source_segments
from yuxi.modules.knowledge.repositories.directories import DirectoryRepository
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.modules.knowledge.repositories.job_access import lock_managed_library, require_idle_library
from yuxi.modules.knowledge.services.documents import file_record_to_meta
from yuxi.modules.knowledge.utils.kb_utils import (
    PREPROCESSED_UPLOADS_KEY,
    content_parser_id,
    resolve_processing_params,
    sanitize_processing_params,
)
from yuxi.shared.errors import DomainError, InvalidInputError


async def register_import(
    *,
    kb_id: str,
    items: list[str],
    params: dict,
    operator_id: str,
    import_id: str | None = None,
    process: bool = False,
    additional_params: dict | None = None,
) -> dict:
    """登记本次导入的文件和作业。重复提交相同请求时返回已有回执。"""
    if not items or len(items) > MAX_IMPORT_ITEMS or len(set(items)) != len(items):
        raise InvalidInputError(f"每次导入需要 1 至 {MAX_IMPORT_ITEMS} 个不同的暂存对象")
    identity = import_id if import_id is not None else hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).hexdigest()
    if not identity or len(identity) > 128:
        raise InvalidInputError("import_id 必须为 1 至 128 个字符")
    request = {"kb_id": kb_id, "items": items, "params": params, "process": process}
    fingerprint = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    repo = DirectoryRepository()
    async with pg_manager.get_async_session_context() as session:
        previous = await repo.import_response(session, operator_id, identity, fingerprint)
        if previous is not None:
            return previous
        await require_idle_library(session, kb_id)

    client = get_minio_client()
    unregistered_copies: dict[str, str] = {}
    try:
        prepared = await _copy_originals(client, kb_id, items, params, additional_params, unregistered_copies)
        async with pg_manager.get_async_session_context() as session:
            response = await _register_prepared(
                session=session,
                repo=repo,
                kb_id=kb_id,
                prepared=prepared,
                params=params,
                operator_id=operator_id,
                identity=identity,
                fingerprint=fingerprint,
                process=process,
            )
            # 退出事务时才提交。先保留回执引用的原件，以免提交确认丢失时误删。
            for entry in response["items"]:
                unregistered_copies.pop(entry["file_id"], None)
    finally:
        for key in unregistered_copies.values():
            try:
                await await_io(client.adelete_file(client.KB_BUCKETS["documents"], key))
            except Exception as exc:
                logger.warning("知识库未登记的副本需离线清理 kb_id={} error={}", kb_id, type(exc).__name__)
    if response.get("job_id"):
        await dispatch_job(response["job_id"])
    return response


@dataclass(kw_only=True)
class _PreparedImportFile:
    """原件已转存。登记时才知道要新建文件还是复用同内容的文件。"""

    item: str
    record: KnowledgeFile
    segments: list[str]
    has_source_path: bool


async def _copy_originals(
    client: MinIOClient,
    kb_id: str,
    items: list[str],
    params: dict,
    additional_params: dict | None,
    unregistered_copies: dict[str, str],
) -> list[_PreparedImportFile]:
    """转存不占用数据库连接。上传前记下本次独占的路径，响应丢失时也能尝试回收。"""
    source_map = params.get("source_paths", {})
    if not isinstance(source_map, dict) or set(source_map) - set(items):
        raise InvalidInputError("来源清单只能引用本次导入对象")
    prepared = []
    for item in items:
        record = _prepare_file(item, kb_id, params)
        bucket, object_name = parse_minio_url(record.path)
        if bucket != client.KB_BUCKETS["documents"] or not object_name.startswith((f"{kb_id}/upload/", "unknown/upload/")):
            raise InvalidInputError("原件不属于目标知识库的暂存区")
        stored_metadata = await client.object_metadata(bucket, object_name)
        original_name = stored_metadata.get("content-disposition")
        if original_name is not None and item not in (params.get(PREPROCESSED_UPLOADS_KEY) or {}):
            record.original_filename = normalize_name(unquote(original_name.removeprefix("attachment; filename*=UTF-8''")))
        source = source_map.get(item, params.get("source_path"))
        has_source = item in source_map or "source_path" in params
        segments = source_segments(source) if has_source else [record.original_filename]
        content = await client.adownload_file(bucket, object_name)
        digest = hashlib.sha256(content).hexdigest()
        if record.content_hash != digest:
            raise InvalidInputError("原件内容与上传指纹不一致")
        key = f"{kb_id}/original/{record.file_id}/source.{record.file_type}"
        unregistered_copies[record.file_id] = key
        original = await await_io(client.aupload_file(bucket_name=bucket, object_name=key, data=content))
        if parse_minio_url(original.url) != (bucket, key):
            raise InvalidInputError("原件转存位置与本次登记不符")
        record.path = original.url
        record.file_size = len(content)
        record.processing_params = resolve_processing_params(additional_params, record.processing_params)
        if has_source:
            record.processing_params["original_source_path"] = source
        prepared.append(_PreparedImportFile(item=item, record=record, segments=segments, has_source_path=has_source))
    return prepared


def _prepare_file(item: str, kb_id: str, params: dict) -> KnowledgeFile:
    """准备待校验的文件。登记事务确认没有同内容文件后才分配目录和名称。"""
    processing_params = sanitize_processing_params(params) or {}
    preprocessed = params.get(PREPROCESSED_UPLOADS_KEY) or {}
    if item in preprocessed:
        # 网页已暂存为 HTML。保留完整来源，解析时不再抓取 URL。
        info = preprocessed[item]
        if not isinstance(info, dict) or not is_minio_url(info.get("path")) or not info.get("content_hash"):
            raise InvalidInputError("网页暂存信息缺少有效的原件地址或指纹")
        source = info.get("filename") or item
        if not isinstance(source, str):
            raise InvalidInputError("网页来源必须是字符串")
        try:
            url = urlsplit(source)
        except ValueError as exc:
            raise InvalidInputError("网页来源地址无效") from exc
        title = unquote(url.path.rsplit("/", 1)[-1]) or url.hostname or "page"
        filename = normalize_name(title[:480] + ".html")
        path, file_type, content_hash = info["path"], "html", info["content_hash"]
        processing_params.update(content_type="file", original_source=source)
    else:
        if not is_minio_url(item):
            raise ValueError(f"File source must be a MinIO URL: {item}")
        path = item
        _, object_name = parse_minio_url(item)
        filename = normalize_name(object_name.rsplit("/", 1)[-1])
        file_type = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        hashes = params.get("content_hashes")
        content_hash = hashes.get(item) if isinstance(hashes, dict) else None
        if not content_hash:
            raise ValueError(f"Missing content_hash for file: {item}")
    return KnowledgeFile(
        kb_id=kb_id,
        file_id=f"file_{uuid4().hex}",
        original_filename=filename,
        path=path,
        file_type=file_type,
        content_hash=content_hash,
        processing_params=processing_params,
    )


async def _register_prepared(*, session, repo, kb_id, prepared, params, operator_id, identity, fingerprint, process) -> dict:
    """在调用方事务中登记目录、文件、回执及作业。"""
    files = KnowledgeFileRepository()
    # 回执先于目录树加锁，跨知识库复用同一标识也不能同时登记。
    previous = await repo.import_response(session, operator_id, identity, fingerprint)
    if previous is not None:
        return previous
    kb = await lock_managed_library(session, kb_id, operator_id, lock_directory=True)
    await require_idle_library(session, kb_id)
    parent_id = params.get("parent_id")
    await repo.parent(session, kb_id, parent_id)

    # 使用数据库自身的名称表达式检查整个 manifest，写入前拒绝重复及类型矛盾。
    source_paths = ["/".join(file.segments) for file in prepared if file.has_source_path]
    keys = await repo.manifest_keys(session, source_paths) if source_paths else []
    paths, directory_paths = set(), set()
    for key in keys:
        if key in paths:
            raise InvalidInputError("来源清单包含等价的重复路径")
        paths.add(key)
        directory_paths.update(str(parent) for parent in PurePosixPath(key).parents if str(parent) != ".")
    if paths & directory_paths:
        raise InvalidInputError("来源清单中的文件同时被用作目录")

    added, failed = [], []
    for index, file in enumerate(prepared):
        candidate = file.record
        record = await files.find_live_file_by_fingerprint(
            session,
            kb_id=kb_id,
            content_hash=candidate.content_hash,
            file_size=candidate.file_size,
            parser_id=content_parser_id(candidate.processing_params),
        )
        if record is None:
            record = candidate
            try:
                async with session.begin_nested():
                    target = parent_id
                    for segment in file.segments[:-1]:
                        folder = await repo.folder(session, kb_id, target, segment, operator_id, reuse=True)
                        target = folder.file_id
                    record.filename = await repo.available_name(session, kb_id, target, file.segments[-1])
                    record.parent_id = target
                    record.status = FileStatus.UPLOADED
                    record.created_by = operator_id
                    session.add(record)
                    await repo.flush(session)
            except DomainError as exc:
                failed.append({"index": index, "item": file.item, "status": "failed", "error": exc.message, "code": exc.code})
                continue
        meta = file_record_to_meta(record)
        added.append({"index": index, "item": file.item, "file_id": record.file_id, "status": record.status, "file_meta": meta})

    response = {
        "import_id": identity,
        "status": "success" if not failed else ("partial_failed" if added else "failed"),
        "message": f"已添加 {len(added)} 个文件，失败 {len(failed)} 个",
        "items": added,
        "failed_items": failed,
        "added": len(added),
        "failed": len(failed),
    }
    # 不同暂存对象可能复用同一文件，作业按首次出现的顺序处理一次。
    ingest_ids = dict.fromkeys(item["file_id"] for item in added if process and item["status"] in PARSE_CLAIM_STATUSES)
    if ingest_ids:
        job, _ = await register_job_in_session(
            session,
            name="知识库文档处理",
            job_type="knowledge_ingest",
            payload={
                "kb_id": kb_id,
                "file_ids": list(ingest_ids),
                "params": {key: params[key] for key in ("auto_index", "chunk_preset_id", "chunk_parser_config") if key in params},
                "operator_id": operator_id,
            },
        )
        response.update(job_id=job.id, status="queued")
    await files.refresh_locked_stats(session, kb)
    session.add(
        KnowledgeImport(
            operator_id=operator_id,
            import_id=identity,
            kb_id=kb_id,
            fingerprint=fingerprint,
            response=response,
        )
    )
    # 在交给提交阶段前确认文件、统计和回执都已写入。写入失败时仍可回收本批原件。
    await session.flush()
    return response
