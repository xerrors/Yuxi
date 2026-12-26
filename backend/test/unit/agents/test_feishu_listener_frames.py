import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from yuxi.modules.channels.base import DirectMessage
from yuxi.modules.channels.feishu import Feishu, parse_message


def message_event():
    return {
        "header": {"event_type": "im.message.receive_v1", "app_id": "app"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_user"}},
            "message": {"chat_type": "p2p", "message_type": "text", "content": '{"text":"你好"}', "chat_id": "oc_c", "message_id": "om_m"},
        },
    }


@pytest.mark.parametrize("path", [("header",), ("event",), ("event", "sender"), ("event", "message"), ("event", "sender", "sender_id")])
def test_parse_message_ignores_non_object_event_members(path):
    event = message_event()
    member = event
    for key in path[:-1]:
        member = member[key]
    member[path[-1]] = ["invalid"]

    assert parse_message("app", event) is None


def test_parse_message_ignores_invalid_unicode_in_text():
    event = message_event()
    event["event"]["message"]["content"] = r'{"text":"\ud800"}'

    assert parse_message("app", event) is None


def mock_listener(monkeypatch, frames):
    stdout = asyncio.StreamReader(limit=512)
    stdout.feed_data(b"ready\n" + b"".join(frames))
    stdout.feed_eof()
    process = Mock(stdout=stdout, wait=AsyncMock(), returncode=None)
    process.stdin = Mock(drain=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    return process


@pytest.mark.asyncio
async def test_listener_discards_bad_frames_and_confirms_valid_message_after_receive(monkeypatch):
    valid = json.dumps(message_event()).encode() + b"\n"
    malformed = [b"not-json\n", b"\xff\n", b"[]\n", b'{"header":"broken"}\n', b"[" * 1200 + b"\n"]
    process = mock_listener(monkeypatch, [*malformed, valid])
    ready = AsyncMock()

    async def receive(message):
        assert ready.await_count == 1
        assert message == DirectMessage("ou_user", "oc_c", "om_m", "你好")
        assert [call.args[0] for call in process.stdin.write.call_args_list[1:]] == [b"ok\n"] * len(malformed)

    receive = AsyncMock(side_effect=receive)
    await Feishu().listen("app", "test", ready, receive)
    assert receive.await_count == 1
    assert [call.args[0] for call in process.stdin.write.call_args_list[1:]] == [b"ok\n"] * (len(malformed) + 1)


@pytest.mark.asyncio
async def test_listener_does_not_ack_when_receive_fails(monkeypatch):
    process = mock_listener(monkeypatch, [json.dumps(message_event()).encode() + b"\n"])

    with pytest.raises(RuntimeError, match="持久化失败"):
        await Feishu().listen("app", "test", AsyncMock(), AsyncMock(side_effect=RuntimeError("持久化失败")))

    assert process.stdin.write.call_count == 1
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
