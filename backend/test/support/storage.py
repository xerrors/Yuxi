"""直接读回测试桶，核对对象存储副作用。"""

import asyncio

from yuxi.infrastructure.minio import MinIOClient


async def object_metadata(storage: MinIOClient, bucket: str, prefix: str = "") -> list[dict]:
    """保留修改时间，便于发现同名对象被覆盖。"""

    def read_objects():
        objects = storage.client.list_objects(bucket, prefix=prefix, recursive=True)
        return [{"object_name": item.object_name, "last_modified": item.last_modified} for item in objects]

    return await asyncio.to_thread(read_objects)
