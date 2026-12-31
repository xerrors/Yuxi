"""停用 API 和 worker 后，检查指定知识库中未引用的原件和 Markdown。"""

import argparse
import asyncio
import re

from yuxi.infrastructure.document_parsing import SUPPORTED_FILE_EXTENSIONS
from yuxi.infrastructure.minio import get_minio_client
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.knowledge.repositories.files import KnowledgeFileRepository
from yuxi.shared.errors import StateConflictError

_ORIGINAL = re.compile(r"(file_[0-9a-f]{32})/source(\.[a-z0-9]+)")
_MARKDOWN = re.compile(r"(file_[0-9a-f]{32})/[0-9a-f]{32}/document\.md")


async def check_objects(kb_id: str) -> int:
    """列出当前格式的未引用对象。检查期间须停掉所有写入进程。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", kb_id):
        raise ValueError("知识库标识无效")
    originals, paused, references = await KnowledgeFileRepository.offline_references(kb_id)
    storage = get_minio_client()

    def scan() -> int:
        count = 0
        for category, folder, pattern in (("documents", "original", _ORIGINAL), ("parsed", "parsed", _MARKDOWN)):
            bucket = storage.KB_BUCKETS[category]
            prefix = f"{kb_id}/{folder}/"
            for obj in storage.client.list_objects(bucket, prefix=prefix, recursive=True):
                key = obj.object_name
                if not key.startswith(prefix) or key in references:
                    continue
                match = pattern.fullmatch(key.removeprefix(prefix))
                if not match or match[1] in paused:
                    continue
                if folder == "original" and (match[1] in originals or match[2] not in SUPPORTED_FILE_EXTENSIONS):
                    continue
                print(f"{bucket}/{key}")
                count += 1
        return count

    return await asyncio.to_thread(scan)


async def main(argv: list[str] | None = None) -> None:
    """每次只核对一个库，命令不会删除对象。"""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--kb-id", action="append", required=True, help="目标知识库 ID")
    args = parser.parse_args(argv)
    if len(args.kb_id) != 1:
        parser.error("每次只能指定一个知识库")
    load_models()
    try:
        count = await check_objects(args.kb_id[0])
        print(f"发现 {count} 个未引用对象")
    except (ValueError, StateConflictError) as exc:
        parser.error(str(exc))
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
