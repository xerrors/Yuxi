"""Agent Run 的 ARQ 投递、Redis 增量和取消提示传输。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re

from arq.connections import ArqRedis

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.redis import get_async_redis_client
from yuxi.infrastructure.redis.queue import get_arq_pool

RUN_CANCEL_KEY_TTL_SECONDS = int(os.getenv("RUN_CANCEL_KEY_TTL_SECONDS", "1800"))
RUN_EVENTS_STREAM_TTL_SECONDS = int(os.getenv("RUN_EVENTS_STREAM_TTL_SECONDS", "7200"))
RUN_EVENTS_STREAM_MAXLEN = int(os.getenv("RUN_EVENTS_STREAM_MAXLEN", "0"))


def _cancel_key(run_id: str) -> str:
    """生成当前 Run 的取消提示键。"""
    return f"run:cancel:{run_id}"


def _event_stream_key(run_id: str) -> str:
    """生成当前 Run 的短期事件流键。"""
    return f"run:events:v2:{run_id}"


async def get_redis_client():
    """取得当前进程共用的短期传输连接。"""
    return await get_async_redis_client()


async def enqueue_agent_run(run_id: str) -> None:
    """只投递 owning transaction 已提交的 Run。"""
    queue = await get_arq_pool()
    await queue.enqueue_job("process_agent_run", run_id, _job_id=f"run:{run_id}")


async def publish_cancel_signal(run_id: str) -> None:
    """尽力发布带过期时间的取消提示。"""
    try:
        redis = await get_redis_client()
        key = _cancel_key(run_id)
        await redis.set(key, "1", ex=RUN_CANCEL_KEY_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"Failed to publish cancel signal for run {run_id}: {e}")


async def publish_cancel_signals(run_ids: list[str]) -> None:
    """并发发布一组 best-effort Run 取消信号。"""
    await asyncio.gather(*(publish_cancel_signal(run_id) for run_id in run_ids))


async def _read_cancel_signal(run_id: str) -> bool:
    """读取当前 Run 的取消提示。"""
    redis = await get_redis_client()
    return bool(await redis.get(_cancel_key(run_id)))


async def wait_for_cancel_signal(run_id: str, poll_interval_seconds: float = 1.0) -> bool:
    """按固定间隔读取 Redis key，直到收到取消或 watcher 被关闭。"""

    poll_interval_seconds = max(0.0, float(poll_interval_seconds))
    loop = asyncio.get_running_loop()
    key_failure_logged = False

    while True:
        attempt_started_at = loop.time()
        try:
            if await _read_cancel_signal(run_id):
                return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not key_failure_logged:
                logger.warning(f"Failed to read cancel signal for run {run_id}: {e}")
                key_failure_logged = True
        else:
            key_failure_logged = False

        remaining = poll_interval_seconds - (loop.time() - attempt_started_at)
        await asyncio.sleep(max(0.0, remaining))


async def clear_cancel_signal(run_id: str) -> None:
    """尽力清除当前 Run 的取消提示。"""
    try:
        redis = await get_redis_client()
        key = _cancel_key(run_id)
        await redis.delete(key)
    except Exception as e:
        logger.warning(f"Failed to clear cancel signal for run {run_id}: {e}")


async def append_run_stream_events(run_id: str, events: list[dict]) -> list[str]:
    """批量写入逐条公开事件，保留顺序与各自恢复位置。"""
    if not events:
        return []
    redis = await get_redis_client()
    key = _event_stream_key(run_id)
    kwargs = {}
    if RUN_EVENTS_STREAM_MAXLEN > 0:
        kwargs = {"maxlen": RUN_EVENTS_STREAM_MAXLEN, "approximate": True}
    async with redis.pipeline(transaction=False) as pipeline:
        for event in events:
            if event.get("yuxi", {}).get("run_id") != run_id:
                raise ValueError("公开事件 Run 归属不一致")
            pipeline.xadd(key, {"version": "2", "event": json.dumps(event, ensure_ascii=False)}, **kwargs)
        pipeline.expire(key, RUN_EVENTS_STREAM_TTL_SECONDS)
        result = await pipeline.execute()
    return [str(cursor) for cursor in result[:-1]]


def _decode_run_stream_row(run_id: str, cursor: str, fields: dict) -> dict:
    """仅接受当前公开格式，不读取旧封套。"""
    if fields.get("version") != "2":
        raise ValueError("Redis 事件格式版本不兼容")
    event = json.loads(fields["event"])
    if event.get("yuxi", {}).get("run_id") != run_id:
        raise ValueError("Redis 事件 Run 归属不一致")
    return {"seq": str(cursor), "event": event}


async def list_run_stream_events(
    run_id: str,
    *,
    after_seq: str = "0-0",
    limit: int = 200,
) -> list[dict]:
    """按游标读取当前 Run 的后续事件。"""
    redis = await get_redis_client()
    key = _event_stream_key(run_id)
    start = "-" if after_seq in {"0-0", ""} else f"({after_seq}"
    rows = await redis.xrange(key, min=start, max="+", count=limit)
    return [_decode_run_stream_row(run_id, event_id, fields) for event_id, fields in rows]


async def list_recent_run_stream_events(run_id: str, *, limit: int = 100) -> list[dict]:
    """从 Redis Stream 反向读取最近的 run events，返回顺序为新到旧。"""
    redis = await get_redis_client()
    key = _event_stream_key(run_id)
    rows = await redis.xrevrange(key, max="+", min="-", count=limit)
    return [_decode_run_stream_row(run_id, event_id, fields) for event_id, fields in rows]


SANDBOX_QUEUE = "sandbox"


def serialize_sandbox_job(job: dict) -> bytes:
    """在共享 Redis 上只接受部署方签发的 JSON 任务，禁止反序列化任意对象。"""
    payload = json.dumps(job, separators=(",", ":")).encode()
    signature = hmac.digest(get_sandbox_queue_signing_key(), b"sandbox-job:" + payload, hashlib.sha256)
    return signature.hex().encode() + b"." + payload


def deserialize_sandbox_job(raw: bytes) -> dict:
    """在 ARQ 解释函数与参数前核验签名及唯一允许的消息形态。"""
    if len(raw) > 512:
        raise ValueError("沙盒任务过长")
    signature, _, payload = raw.partition(b".")
    expected = hmac.digest(get_sandbox_queue_signing_key(), b"sandbox-job:" + payload, hashlib.sha256)
    if not hmac.compare_digest(signature, expected.hex().encode()):
        raise ValueError("沙盒任务签名无效")
    job = json.loads(payload)
    match job:
        case {"f": "process_sandbox_command", "a": [str(command_id)], "k": {}, "t": None, "et": int()}:
            if len(job) == 5 and not job["k"] and re.fullmatch("[0-9a-f]{32}", command_id):
                return job
    raise ValueError("沙盒任务格式无效")


def get_sandbox_queue_signing_key() -> bytes:
    """读取独立的沙盒队列签名密钥。"""
    key = os.getenv("SANDBOX_QUEUE_SIGNING_KEY", "").encode()
    if len(key) < 32:
        raise ValueError("SANDBOX_QUEUE_SIGNING_KEY 必须至少包含 32 字节")
    return key


async def enqueue_sandbox_command(command_id: str) -> bool:
    """投递已登记的编号。队列不可用时保留原许可，交给 Worker 定时补发。"""
    try:
        async with asyncio.timeout(3):
            pool = await get_arq_pool()
            queue = ArqRedis(connection_pool=pool.connection_pool, job_serializer=serialize_sandbox_job)
            await queue.enqueue_job("process_sandbox_command", command_id, _queue_name=SANDBOX_QUEUE, _job_id=f"sandbox:{command_id}")
        return True
    except Exception as exc:
        logger.warning("沙盒命令投递待补发，command_id={}，error_type={}", command_id, type(exc).__name__)
        return False


async def publish_sandbox_event(command_id: str) -> None:
    """唤醒正在等待 Runner 接手或结算的工具。"""
    try:
        async with asyncio.timeout(1):
            redis = await get_redis_client()
            key = f"sandbox:events:{command_id}"
            async with redis.pipeline() as pipe:
                pipe.xadd(key, {"changed": "1"}, maxlen=4, approximate=False)
                pipe.expire(key, 660)
                await pipe.execute()
    except Exception:
        logger.warning("沙盒命令通知暂不可用，command_id={}", command_id)


async def wait_sandbox_event(command_id: str, cursor: str, timeout: float) -> str:
    """从上次事件之后阻塞读，首次从 0-0 读取已提交事件。"""
    if timeout <= 0:
        return cursor
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        async with asyncio.timeout_at(deadline):
            redis = await get_redis_client()
            events = await redis.xread({f"sandbox:events:{command_id}": cursor}, block=max(1, int(timeout * 1000)))
            return events[0][1][-1][0] if events else cursor
    except Exception as exc:
        # Redis 故障时每秒最多回查一次，正常到期立即回读数据库。
        remaining = deadline - loop.time()
        if remaining > 0:
            logger.debug("沙盒命令通知不可用，error_type={}", type(exc).__name__)
            await asyncio.sleep(min(1, remaining))
        return cursor
