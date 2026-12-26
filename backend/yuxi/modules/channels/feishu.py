"""飞书自建应用机器人，无需个人 OAuth 或公网回调。"""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from urllib.parse import quote

import httpx

from yuxi.modules.channels.base import DirectMessage

_API = "https://open.feishu.cn/open-apis"


def _json_object(raw: str | bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _member(value: dict, key: str) -> dict:
    member = value.get(key)
    return member if isinstance(member, dict) else {}


def parse_message(account: str, payload: object) -> DirectMessage | None:
    """仅接受当前应用收到的人类私聊文本，忽略群聊、机器人及其他事件。"""
    if not isinstance(payload, dict):
        return None
    header = _member(payload, "header")
    if header.get("event_type") != "im.message.receive_v1" or header.get("app_id") != account:
        return None
    event = _member(payload, "event")
    sender = _member(event, "sender")
    msg = _member(event, "message")
    if sender.get("sender_type") != "user" or msg.get("chat_type") != "p2p" or msg.get("message_type") != "text":
        return None
    content = msg.get("content")
    if not isinstance(content, str):
        return None
    body = _json_object(content).get("text")
    if not isinstance(body, str):
        return None
    try:
        body.encode("utf-8")
    except UnicodeEncodeError:
        # JSON 转义可携带孤立代理项，不能交给后续持久化。
        return None
    ids = (_member(sender, "sender_id").get("open_id"), msg.get("chat_id"), msg.get("message_id"))
    if not all(isinstance(v, str) and len(v) <= 128 and v.isascii() and v.replace("_", "").replace("-", "").isalnum() for v in ids):
        return None
    return DirectMessage(*ids, body)


async def _event_frames(stdout: asyncio.StreamReader) -> AsyncIterator[bytes | None]:
    """按行读取父子进程协议。超限后丢弃整行，保留下一个完整事件。"""
    oversized = False
    while True:
        try:
            line = await stdout.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            await stdout.readexactly(exc.consumed)
            oversized = True
        except asyncio.IncompleteReadError:
            return
        else:
            yield None if oversized else line
            oversized = False


async def _request(client, path, data=None, token=None):
    response = await client.request(
        "POST" if data is not None else "GET", _API + path, json=data, headers={"Authorization": f"Bearer {token}"} if token else {}
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") != 0:
        raise ValueError("飞书接口调用失败")
    return result


async def _token(client, account, secret):
    result = await _request(client, "/auth/v3/tenant_access_token/internal", {"app_id": account, "app_secret": secret})
    return result["tenant_access_token"]


class Feishu:
    """通过长连接接收消息，使用应用凭据以机器人身份回复。"""

    key = "feishu"
    name = "飞书"
    text_limit = 3000

    async def verify(self, account, secret):
        """验证自建应用凭据和机器人能力。"""
        async with httpx.AsyncClient(timeout=6) as client:
            token = await _token(client, account, secret)
            result = await _request(client, "/bot/v3/info", token=token)
            if not (result.get("bot") or {}).get("open_id"):
                raise ValueError("未开启机器人能力")

    async def reply(self, account, secret, message_id, body, dedup_key):
        """用稳定 UUID 回复原私聊消息。"""
        async with httpx.AsyncClient(timeout=6) as client:
            token = await _token(client, account, secret)
            await _request(
                client,
                f"/im/v1/messages/{quote(message_id, safe='')}/reply",
                {
                    "msg_type": "text",
                    "content": json.dumps({"text": body}, ensure_ascii=False),
                    "uuid": dedup_key,
                },
                token,
            )

    async def send(self, account, secret, peer, body, dedup_key):
        """用机器人发消息接口和稳定 UUID 发送到配对的 open_id。"""
        async with httpx.AsyncClient(timeout=6) as client:
            token = await _token(client, account, secret)
            await _request(
                client,
                "/im/v1/messages?receive_id_type=open_id",
                {
                    "receive_id": peer,
                    "msg_type": "text",
                    "content": json.dumps({"text": body}, ensure_ascii=False),
                    "uuid": dedup_key,
                },
                token,
            )

    async def listen(self, account, secret, ready, receive):
        """隔离 SDK 自有事件循环。凭据只经过匿名管道，子进程不输出 SDK 日志。"""
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "yuxi.modules.channels.feishu_listener",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1024 * 1024,
        )
        try:
            process.stdin.write(json.dumps([account, secret]).encode() + b"\n")
            await process.stdin.drain()
            if await asyncio.wait_for(process.stdout.readline(), timeout=35) != b"ready\n":
                raise ConnectionError("飞书连接未建立")
            await ready()
            async for line in _event_frames(process.stdout):
                message = parse_message(account, _json_object(line)) if line is not None else None
                if message is not None:
                    await receive(message)
                # 无效事件无需接收提交，确认后释放子进程的单条事件等待。
                process.stdin.write(b"ok\n")
                await process.stdin.drain()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
