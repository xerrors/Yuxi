"""两种部署共用的 API/worker/runner E2E。

确定性 OpenAI replay 让真实 worker 创建 Run 并调用 `execute`；宿主文件通过公开
Viewer API 回读，Run 终态后检查会话容器和个人 VM 的复用。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import asyncpg
import httpx
import pytest
import pytest_asyncio

from test.e2e.conftest import E2E_BASE_URL, E2E_PASSWORD, E2E_USERNAME
from test.e2e.e2e_helpers import (
    archive_public_thread,
    output_text,
    wait_for_consumed_input,
    wait_for_terminal_turn,
    wait_model_provider_cache,
)
from test.support.openai_replay_server import send_openai_sse_response
from test.support.postgres import postgres_dsn
from test.support.public_api import delete_agent

pytestmark = [pytest.mark.self_managed_resources, pytest.mark.e2e, pytest.mark.asyncio, pytest.mark.timeout(240)]

MARKER = "container-e2e-ok"
COMMAND = (
    "set -e; printf 'run\\n' >> /tmp/agent-execution-count; wc -l < /tmp/agent-execution-count >> counts.txt; "
    f"hostname >> containers.txt; printf '{MARKER}' > e2e.txt; pwd; id"
)
DONE = "CONTAINER_E2E_DONE"


READ_INPUT = "READ_ORIGINAL_COMMAND_E2E"
FAILURE = "LONG_COMMAND_TEST_FAILED"
FAILURE_DETAIL = "EARLIER_FAILURE_DETAIL"
READ_OUTPUT_CALL = "call-read-retained-output"
LONG_INPUT = "LONG_COMMAND_E2E"
LONG_COMMAND = (
    "printf 'started\\n'; printf 'once\\n' >> once.txt; sleep 6; printf 'middle\\n'; sleep 16; printf 'x%.0s' {1..3500}; "
    f"printf '{FAILURE_DETAIL}\\n'; printf 'x%.0s' {{1..15300}}; printf '{FAILURE}\\n' >&2; exit 7"
)
BACKGROUND_TIMEOUT = "BACKGROUND_HARD_TIMEOUT_E2E"
TIMEOUT_COMMAND = "printf 'before-timeout'; sleep 90; touch timed-out-too-late.txt"
CANCEL_INPUT = "LONG_COMMAND_CANCEL_E2E"
CANCEL_COMMAND = (
    "printf 'before-cancel'; printf 'once\\n' >> cancel-started.txt; "
    "while [ ! -f allow-command-finish ]; do sleep .1; done; printf finished > command-after-cancel.txt"
)
BATCH_INPUT = "LONG_COMMAND_BATCH_E2E"
APPROVAL_INPUT = "LONG_COMMAND_APPROVAL_E2E"
DENIED_INPUT = "LONG_COMMAND_DENIED_E2E"
STOP_INPUT = "STOP_ONE_OF_TWO_E2E"
REJECT_STOP_INPUT = "REJECT_STOP_E2E"
LARGE_INPUT = "LARGE_OUTPUT_E2E"
EXIT_124_INPUT = "LONG_COMMAND_EXIT_124_E2E"
OFFLINE_CHAT_FIRST = "OFFLINE_CHAT_FIRST_E2E"
OFFLINE_CHAT_SECOND = "OFFLINE_CHAT_SECOND_E2E"
OFFLINE_CHAT_REPLIES = {
    OFFLINE_CHAT_FIRST: "第一条消息已回复",
    OFFLINE_CHAT_SECOND: "第二条消息已回复",
}


async def test_agent_execute_reuses_session_container(container_agent):
    """真实 Agent 跨 Run 保留会话容器内的临时文件。"""
    client, headers, slug, replay = container_agent
    if replay.backend == "cube":
        pytest.skip("临时容器身份只适用于 Container")
    consumed = await start_turn(client, headers, slug, f"Use the terminal to run exactly this command: `{COMMAND}`. Then reply {DONE}.")
    thread_id = consumed["thread_id"]
    assert await asyncio.to_thread(replay.started.wait, 60), "旧 Run 未执行命令并到达模型安全点"
    response = await client.post(
        f"/api/v1/agents/sessions/{thread_id}/events",
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
        json={
            "events": [
                {
                    "type": "agent.session.input.message",
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": MARKER}]}],
                    "yuxi": {"mode": "steer"},
                }
            ]
        },
    )
    assert response.status_code == 202, response.text
    replay.release.set()
    turn = await wait_for_terminal_turn(client, headers, thread_id, consumed["turn_id"], timeout=180)
    assert turn["status"] == "completed", turn
    assert output_text(turn["yuxi"]["output"]) == DONE
    file_response = await viewer_file(client, headers, thread_id, "e2e.txt")
    assert file_response.status_code == 200, file_response.text
    assert file_response.json()["content"] == MARKER
    await wait_sandbox_idle(client, headers, expected_backend="container")
    containers = await viewer_file(client, headers, thread_id, "containers.txt")
    assert containers.status_code == 200, containers.text
    identities = containers.json()["content"].splitlines()
    assert len(identities) == 2 and len(set(identities)) == 1, identities
    counts = await viewer_file(client, headers, thread_id, "counts.txt")
    assert counts.status_code == 200, counts.text
    assert counts.json()["content"].split() == ["1", "2"]
    connection = await asyncpg.connect(postgres_dsn())
    try:
        runs = await connection.fetch(
            "SELECT id,status,resume_from_run_id,runtime_cleanup_pending FROM agent_runs WHERE thread_id=$1 ORDER BY created_at",
            thread_id,
        )
        assert [row["status"] for row in runs] == ["yielded", "completed"]
        assert all(not row["runtime_cleanup_pending"] for row in runs)
        assert turn["yuxi"]["result_run_id"] == runs[-1]["id"]
        assert runs[1]["resume_from_run_id"] == runs[0]["id"]
    finally:
        await connection.close()


@pytest.mark.skipif(
    os.getenv("CONTAINER_E2E_RUNNER_OFFLINE") != "1",
    reason="需要显式配置 Runner 离线的 Container E2E 部署",
)
async def test_pure_chat_dispatches_with_container_runner_offline(container_agent):
    """离线 Runner 不阻塞纯聊天结算或同线程已入队的后续输入。"""
    client, headers, slug, replay = container_agent
    ready = await client.get("/api/system/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["degraded"] and ready.json()["components"]["sandbox"]["status"] == "error", ready.text
    sandbox = await client.get("/api/user/sandbox", headers=headers)
    assert sandbox.status_code == 502 and sandbox.json()["detail"] == "沙盒服务暂不可用，请稍后重试", sandbox.text

    first = await start_turn(client, headers, slug, OFFLINE_CHAT_FIRST)
    thread_id, turn_id = first["thread_id"], first["turn_id"]
    try:
        assert await asyncio.to_thread(replay.started.wait, 30), "首条纯聊天未到达模型回放的阻塞点"
        queued = await client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
            json={
                "events": [
                    {
                        "type": "agent.session.input.message",
                        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": OFFLINE_CHAT_SECOND}]}],
                        "yuxi": {"mode": "follow_up"},
                    }
                ]
            },
        )
        assert queued.status_code == 202, queued.text
        receipt = queued.json()
        pending = await client.get(f"/api/v1/agents/sessions/{thread_id}/inputs/{receipt['input_id']}", headers=headers)
        assert pending.status_code == 200 and pending.json()["status"] == "pending", pending.text
        replay.release.set()

        first_turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id)
        second = await wait_for_consumed_input(client, headers, receipt)
        turn_id = second["turn_id"]
        second_turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id)
        assert first["turn_id"] != second["turn_id"] and first["run_id"] != second["run_id"]
        for consumed, turn, prompt in ((first, first_turn, OFFLINE_CHAT_FIRST), (second, second_turn, OFFLINE_CHAT_SECOND)):
            assert turn["status"] == "completed", turn
            assert turn["yuxi"]["result_run_id"] == consumed["run_id"]
            assert output_text(turn["yuxi"]["output"]) == OFFLINE_CHAT_REPLIES[prompt]

        connection = await asyncpg.connect(postgres_dsn())
        try:
            # Turn 终态先提交，清理责任由独立事务释放。
            deadline = asyncio.get_running_loop().time() + 10
            while True:
                runs = await connection.fetch(
                    "SELECT id,status,runtime_cleanup_pending FROM agent_runs WHERE thread_id=$1 ORDER BY execution_seq",
                    thread_id,
                )
                assert [row["id"] for row in runs] == [first["run_id"], second["run_id"]]
                assert all(row["status"] == "completed" for row in runs), runs
                if all(not row["runtime_cleanup_pending"] for row in runs):
                    break
                assert asyncio.get_running_loop().time() < deadline, runs
                await asyncio.sleep(0.1)
        finally:
            await connection.close()
    finally:
        replay.release.set()
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def viewer_file(client, headers, thread_id, name):
    """通过授权文件边界读回沙盒副作用。"""
    return await client.get("/api/viewer/filesystem/file", headers=headers, params={"thread_id": thread_id, "path": f"/{name}"})


async def saved_receipt(client, headers, thread_id, path):
    """从用户可见的项目文件回读自动转存的完整工具结果。"""
    response = await viewer_file(client, headers, thread_id, path.removeprefix("/"))
    assert response.status_code == 200, response.text
    return json.loads(response.json()["content"])


def saved_receipt_path(message):
    """从真实工具消息的转存引用提取路径。"""
    path = message["content"].splitlines()[0].split("at this path: ", 1)[1]
    return path[path.index("/outputs/large_tool_results/") :]


async def test_background_command_continues_after_turn_and_is_read_next_turn(container_agent):
    """下一轮通过 wait_command 找回原编号，读取退出码和增量输出。"""
    client, headers, slug, replay = container_agent
    started = asyncio.get_running_loop().time()
    consumed = await start_turn(client, headers, slug, LONG_INPUT)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        first = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=180)
        assert first["status"] == "completed", replay.failure or first
        assert output_text(first["yuxi"]["output"]) == "测试还在后台运行"
        assert asyncio.get_running_loop().time() - started >= 7
        assert replay.command_id
        archived = await client.post(f"/api/v1/agents/sessions/{thread_id}/archive", headers=headers)
        assert archived.status_code == 409, archived.text
        response = await client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
            json={
                "events": [
                    {
                        "type": "agent.session.input.message",
                        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": READ_INPUT}]}],
                    }
                ]
            },
        )
        assert response.status_code == 202, response.text
        later = await wait_for_consumed_input(client, headers, response.json())
        assert later["run_id"] != consumed["run_id"]
        answered = await wait_for_terminal_turn(client, headers, thread_id, later["turn_id"], timeout=180)
        assert answered["status"] == "completed", replay.failure or answered
        assert output_text(answered["yuxi"]["output"]) == f"测试失败，退出码 7，{FAILURE}"
        connection = await asyncpg.connect(postgres_dsn())
        try:
            saved = await connection.fetchrow(
                "SELECT output, truncated, exit_code FROM session_commands JOIN sandbox_executions USING (id) WHERE id=$1",
                replay.command_id,
            )
        finally:
            await connection.close()
        assert saved["exit_code"] == 7 and not saved["truncated"] and len(saved["output"]) > 18000
        assert FAILURE in saved["output"] and FAILURE_DETAIL in saved["output"]
        receipt = await saved_receipt(client, headers, thread_id, replay.read_output_path)
        assert receipt["command_id"] == replay.command_id and receipt["status"] == "exited" and receipt["exit_code"] == 7
        assert receipt["output"] == saved["output"][len("started\nmiddle\n") :]
        assert receipt["next_cursor"] == len(saved["output"]) and not receipt["truncated"]
        assert "result_tail" not in receipt
        assert (await viewer_file(client, headers, thread_id, "once.txt")).json()["content"] == "once\n"
        other = await start_turn(client, headers, slug, DENIED_INPUT)
        try:
            denied = await wait_for_terminal_turn(client, headers, other["thread_id"], other["turn_id"], timeout=180)
            assert output_text(denied["yuxi"]["output"]) == "其他对话的命令不可读取"
        finally:
            await archive_public_thread(client, headers, other["thread_id"], turn_id=other["turn_id"])
        await wait_sandbox_idle(client, headers)
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


@pytest.mark.parametrize(
    ("scenario", "text", "absent"),
    [
        (BACKGROUND_TIMEOUT, "命令达到硬超时", "timed-out-too-late.txt"),
        (EXIT_124_INPUT, "命令自行退出 124", None),
    ],
)
async def test_execute_distinguishes_hard_timeout_from_shell_exit_124(container_agent, scenario, text, absent):
    """真实硬超时保留已收到的输出，用户命令的退出码 124 保持实际退出。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, scenario)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=180)
        assert turn["status"] == "completed", replay.failure or turn
        assert output_text(turn["yuxi"]["output"]) == text
        await wait_sandbox_idle(client, headers)
        if absent:
            file = await viewer_file(client, headers, thread_id, absent)
            assert file.status_code == 404, file.text
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def test_cancel_run_leaves_sandbox_command_running(container_agent):
    """取消 Run 后，已提交的沙盒命令仍可执行到自然退出。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, CANCEL_INPUT)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        assert await asyncio.to_thread(replay.started.wait, 70), replay.failure
        response = await client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
            json={"events": [{"type": "agent.session.input.cancel", "yuxi": {"turn_id": turn_id}}]},
        )
        assert response.status_code == 202, response.text
        turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=180)
        assert turn["status"] == "cancelled", turn
        start = await viewer_file(client, headers, thread_id, "cancel-started.txt")
        assert start.status_code == 200, start.text
    finally:
        replay.release.set()
        # Run 的终态可见后，释放命令仍在等待的文件信号。
        released = await client.post(
            "/api/viewer/filesystem/upload",
            headers=headers,
            data={"thread_id": thread_id, "parent_path": "/"},
            files={"files": ("allow-command-finish", b"go", "text/plain")},
        )
        assert released.status_code == 200, released.text
        await wait_sandbox_idle(client, headers)
        try:
            after = await viewer_file(client, headers, thread_id, "command-after-cancel.txt")
            assert after.status_code == 200 and after.json()["content"] == "finished", after.text
        finally:
            await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def test_execute_shares_a_batch_with_a_question(container_agent):
    """普通并行批次中提问与已授权的命令各自执行。"""
    client, headers, slug, _ = container_agent
    consumed = await start_turn(client, headers, slug, BATCH_INPUT)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        waitpoint = await wait_for_action(client, headers, thread_id, turn_id)
        assert waitpoint["questions"][0]["question"] == "工作目录用哪个名称？"
        await wait_sandbox_idle(client, headers)
        side_effect = await viewer_file(client, headers, thread_id, "parallel-interrupt.txt")
        assert side_effect.status_code == 200 and side_effect.json()["content"] == "started", side_effect.text
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def wait_for_action(client, headers, thread_id, turn_id, previous=None):
    """读取当前 Turn 持久化的人工等待点。"""
    async with asyncio.timeout(75):
        while True:
            response = await client.get(f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}", headers=headers)
            assert response.status_code == 200, response.text
            turn = response.json()
            if turn["status"] == "requires_action" and turn["yuxi"]["waitpoint"]["id"] != previous:
                return turn["yuxi"]["waitpoint"]
            assert turn["status"] not in {"failed", "completed", "cancelled"}, turn
            await asyncio.sleep(0.1)


async def decide_approval(client, headers, thread_id, turn_id, waitpoint, choices):
    """对指定等待点提交完整的逐调用决定。"""
    decisions = [{"call_id": call["call_id"], "decision": choice} for call, choice in zip(waitpoint["calls"], choices, strict=True)]
    response = await client.post(
        f"/api/v1/agents/sessions/{thread_id}/events",
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
        json={
            "events": [
                {
                    "type": "yuxi.session.input.resume",
                    "turn_id": turn_id,
                    "waitpoint_id": waitpoint["id"],
                    "response": {
                        "type": "approval",
                        "decisions": decisions,
                    },
                }
            ],
        },
    )
    assert response.status_code == 202, response.text


async def test_rejecting_stop_preserves_the_approved_command(container_agent):
    """执行获批后拒绝停止，跨审批 Run 的原命令仍须写完文件且没有停止标记。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, REJECT_STOP_INPUT, approval_mode="default")
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        first = await wait_for_action(client, headers, thread_id, turn_id)
        await decide_approval(client, headers, thread_id, turn_id, first, ["approve"])
        stop = await wait_for_action(client, headers, thread_id, turn_id, previous=first["id"])
        assert replay.command_id and replay.command_id in json.dumps(stop["calls"])
        await decide_approval(client, headers, thread_id, turn_id, stop, ["reject"])
        turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=180)
        assert output_text(turn["yuxi"]["output"]) == "原命令已完成", replay.failure or turn["status"]
        assert (await viewer_file(client, headers, thread_id, "continued.txt")).json()["content"] == "done"
        await wait_sandbox_idle(client, headers)
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def test_mixed_approval_resumes_only_approved_execute(container_agent):
    """同一模型批次含拒绝结果时，获批准的命令仍正常执行。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, APPROVAL_INPUT, approval_mode="default")
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        waitpoint = await wait_for_action(client, headers, thread_id, turn_id)
        first, second = waitpoint["calls"]
        assert first["call_id"] != second["call_id"]
        await decide_approval(client, headers, thread_id, turn_id, waitpoint, ["approve", "reject"])
        turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=180)
        assert turn["status"] == "completed", replay.failure or turn
        approved = await viewer_file(client, headers, thread_id, "approved.txt")
        rejected = await viewer_file(client, headers, thread_id, "rejected.txt")
        assert approved.status_code == 200 and approved.json()["content"] == "approved", approved.text
        assert rejected.status_code == 404, rejected.text
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


@pytest.mark.parametrize(("scenario", "expected"), [(STOP_INPUT, "已单独停止"), (LARGE_INPUT, "已读完整输出")])
async def test_sandbox_commands_in_parallel(container_agent, scenario, expected):
    """在真实队列和沙盒上核对并行输出、单独停止及持久的进程结局。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, scenario)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        turn = await wait_for_terminal_turn(client, headers, thread_id, turn_id, timeout=180)
        assert output_text(turn["yuxi"]["output"]) == expected, replay.failure or turn["status"]
        await wait_sandbox_idle(client, headers)
        connection = await asyncpg.connect(postgres_dsn())
        try:
            rows = await connection.fetch(
                "SELECT status,output_position,claimed_at,executor_id,cleanup_pending "
                "FROM session_commands JOIN sandbox_executions USING (id) WHERE run_id=$1",
                consumed["run_id"],
            )
        finally:
            await connection.close()
        assert len(rows) == 2 and all(row["claimed_at"] and row["executor_id"] and not row["cleanup_pending"] for row in rows)
        if scenario == STOP_INPUT:
            assert sorted(row["status"] for row in rows) == ["cancelled", "exited"]
            assert (await viewer_file(client, headers, thread_id, "should-not-exist")).status_code == 404
            assert (await viewer_file(client, headers, thread_id, "sibling.txt")).json()["content"] == "done"
        else:
            assert all(row["status"] == "exited" and row["output_position"] == 102400 for row in rows)
            assert len(replay.saved_paths) == 2
            for path in replay.saved_paths:
                receipt = await saved_receipt(client, headers, thread_id, path)
                assert receipt["output"] == "x" * 102400 and receipt["next_cursor"] == 102400
                assert receipt["exit_code"] == 0 and not receipt["truncated"]
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


class ReplayHandler(BaseHTTPRequestHandler):
    """主 Run 返回 execute 工具调用；标题等其它请求返回普通文本。"""

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload.get("messages") or []
        tool_names = {item.get("function", {}).get("name") for item in payload.get("tools") or [] if isinstance(item, dict)}
        markers = (
            READ_INPUT,
            LONG_INPUT,
            BACKGROUND_TIMEOUT,
            CANCEL_INPUT,
            BATCH_INPUT,
            APPROVAL_INPUT,
            DENIED_INPUT,
            STOP_INPUT,
            REJECT_STOP_INPUT,
            LARGE_INPUT,
            EXIT_124_INPUT,
            *OFFLINE_CHAT_REPLIES,
            MARKER,
        )
        # 相邻轮之间框架可能追加上下文消息；以实际提交的测试输入定位本轮工具结果。
        user_text, scenario, tool_messages = "", None, []
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.get("role") != "user":
                continue
            value = message.get("content")
            user_text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            scenario = next((marker for marker in markers if marker in user_text), None)
            if scenario:
                tool_messages = [m for m in messages[index + 1 :] if m.get("role") == "tool"]
                break
        if tool_names and scenario in OFFLINE_CHAT_REPLIES:
            if scenario == OFFLINE_CHAT_FIRST:
                self.server.started.set()
                if not self.server.release.wait(60):
                    self.send_error(504, "offline chat gate timed out")
                    return
            return self._stream(payload, [{"role": "assistant", "content": OFFLINE_CHAT_REPLIES[scenario]}], "stop")
        if tool_names and scenario and scenario != MARKER:
            try:
                self._commands(payload, scenario, tool_messages)
            except (AssertionError, KeyError, ValueError) as exc:
                self.server.failure = str(exc) or "模型请求偏离预期"
                self.send_error(500, "Unexpected command receipt")
            return
        if "execute" in tool_names and MARKER in user_text:
            if not tool_messages:
                return self._tool(payload, "execute", {"command": COMMAND})
            if not self.server.started.is_set():
                self.server.started.set()
                if not self.server.release.wait(90):
                    self.send_error(504, "steer gate timed out")
                    return
            delta = {"role": "assistant", "content": DONE}
            finish = "stop"
        else:
            delta = {"role": "assistant", "content": "Container E2E"}
            finish = "stop"
        self._stream(payload, [delta], finish)

    def _commands(self, payload, scenario, tool_messages):
        """依据真实工具回执选择下一步，支持本轮结束后再查询。"""
        turn = self.server
        if scenario == REJECT_STOP_INPUT:
            if not tool_messages:
                return self._tool(payload, "execute", {"command": "sleep 25; printf done > continued.txt", "wait_seconds": 2})
            if len(tool_messages) == 1:
                receipt = json.loads(tool_messages[0]["content"])
                assert receipt["status"] == "running"
                turn.command_id = receipt["command_id"]
                return self._tool(payload, "stop_command", {"command_id": turn.command_id})
            if len(tool_messages) == 2:
                return self._tool(payload, "wait_command", {"command_id": turn.command_id})
            receipt = json.loads(tool_messages[-1]["content"])
            assert receipt["status"] == "exited" and receipt["exit_code"] == 0 and not receipt["cancel_requested"]
            return self._stream(payload, [{"role": "assistant", "content": "原命令已完成"}], "stop")
        if scenario == STOP_INPUT:
            return self._stop_one(payload, tool_messages)
        if scenario == LARGE_INPUT:
            return self._large_output(payload, tool_messages)
        if not tool_messages:
            if scenario == DENIED_INPUT:
                return self._tool(payload, "wait_command", {"command_id": turn.command_id})
            if scenario == READ_INPUT:
                assert "list_commands" not in {t["function"]["name"] for t in payload["tools"]}
                return self._tool(payload, "wait_command", {})
            if scenario in {BATCH_INPUT, APPROVAL_INPUT}:
                tools = (
                    [
                        ("execute", {"command": "printf started > parallel-interrupt.txt"}),
                        ("ask_user_question", {"questions": [{"question": "工作目录用哪个名称？"}]}),
                    ]
                    if scenario == BATCH_INPUT
                    else [
                        ("execute", {"command": "printf 'approved' > approved.txt"}),
                        ("execute", {"command": "printf 'rejected' > rejected.txt"}),
                    ]
                )
                return self._tools(payload, tools)
            commands = {
                LONG_INPUT: (LONG_COMMAND, 120),
                BACKGROUND_TIMEOUT: (TIMEOUT_COMMAND, 22),
                CANCEL_INPUT: (CANCEL_COMMAND, 90),
                EXIT_124_INPUT: ("printf 'ordinary-exit'; exit 124", 12),
            }
            command, timeout = commands[scenario]
            arguments = {"command": command, "timeout": timeout}
            if scenario == LONG_INPUT:
                arguments["wait_seconds"] = 2
            return self._tool(payload, "execute", arguments)

        last = tool_messages[-1]
        if scenario == DENIED_INPUT:
            assert "命令不可用" in last["content"], last
            return self._stream(payload, [{"role": "assistant", "content": "其他对话的命令不可读取"}], "stop")
        if scenario == EXIT_124_INPUT:
            result = json.loads(last["content"])
            assert len(result["command_id"]) == 32
            assert result["status"] == "exited" and result["exit_code"] == 124
            assert result["output"] == "ordinary-exit" and result["next_cursor"] == len("ordinary-exit")
            return self._stream(payload, [{"role": "assistant", "content": "命令自行退出 124"}], "stop")
        if scenario == APPROVAL_INPUT:
            return self._stream(payload, [{"role": "assistant", "content": "已处理审批"}], "stop")
        if scenario == READ_INPUT and len(tool_messages) == 2:
            assert last["tool_call_id"] == READ_OUTPUT_CALL
            turn.read_output_path = saved_receipt_path(last)
            assert f'"command_id": "{turn.command_id}"' in last["content"]
            cursor = re.search(r'"next_cursor": (\d+)', last["content"])
            assert cursor is not None
            return self._tool(payload, "wait_command", {"command_id": turn.command_id, "cursor": int(cursor[1])})
        result = json.loads(last["content"])
        if scenario == READ_INPUT and isinstance(result, list):
            [original] = result
            assert original["command"] == LONG_COMMAND and original["command_id"] == turn.command_id, result
            return self._tool(
                payload,
                "wait_command",
                {"command_id": original["command_id"], "wait_seconds": 75, "cursor": turn.next_cursor},
                call_id=READ_OUTPUT_CALL,
            )
        if scenario == CANCEL_INPUT:
            assert result["status"] == "running" and result["output"] == "before-cancel", result
            first_request = not turn.started.is_set()
            turn.started.set()
            if first_request and not turn.release.wait(55):
                raise AssertionError("取消测试没有释放模型请求")
            return self._stream(payload, [{"role": "assistant", "content": "已受理"}], "stop")
        if scenario == LONG_INPUT:
            if len(tool_messages) == 1:
                assert result["status"] == "running" and result["output"] == "started\n", result
                turn.command_id = result["command_id"]
                return self._tool(
                    payload, "wait_command", {"command_id": turn.command_id, "wait_seconds": 7, "cursor": result["next_cursor"]}
                )
            assert result["command_id"] == turn.command_id and result["status"] == "running" and result["output"] == "middle\n", result
            turn.next_cursor = result["next_cursor"]
            return self._stream(payload, [{"role": "assistant", "content": "测试还在后台运行"}], "stop")
        if scenario == BACKGROUND_TIMEOUT and result["status"] == "running":
            assert result["output"] == ("before-timeout" if len(tool_messages) == 1 else ""), result
            assert len(tool_messages) <= 2, "wait did not eventually return a terminal result"
            wait_seconds = 2 if len(tool_messages) == 1 else 600
            return self._tool(
                payload, "wait_command", {"command_id": result["command_id"], "wait_seconds": wait_seconds, "cursor": result["next_cursor"]}
            )
        if scenario == BACKGROUND_TIMEOUT:
            assert len(tool_messages) == 3, "first wait should return the still-running original command"
            assert result["status"] == "timed_out" and result["exit_code"] is None and result["output"] == "", result
            return self._stream(payload, [{"role": "assistant", "content": "命令达到硬超时"}], "stop")
        assert scenario == READ_INPUT and result["command_id"] == turn.command_id
        assert result["status"] == "exited" and result["exit_code"] == 7 and "result_tail" not in result, result
        assert result["output"] == "" and not result["truncated"], result
        self._stream(payload, [{"role": "assistant", "content": f"测试失败，退出码 7，{FAILURE}"}], "stop")

    def _stop_one(self, payload, messages):
        """两个执行槽都有命令时，单独停止一条并读回另一条的真实退出。"""
        if not messages:
            return self._tools(
                payload,
                [
                    ("execute", {"command": "printf target; sleep 45; touch should-not-exist", "wait_seconds": 2}),
                    ("execute", {"command": "printf sibling; sleep 9; printf done > sibling.txt", "wait_seconds": 2}),
                ],
            )
        if len(messages) == 2:
            results = [json.loads(message["content"]) for message in messages]
            assert all(row["status"] == "running" for row in results)
            # 输出合并写入可能晚于首次等待，用原工具调用编号识别目标。
            by_call = {message["tool_call_id"]: row["command_id"] for message, row in zip(messages, results, strict=True)}
            ids = dict(zip(("target", "sibling"), (by_call[call] for call in self.server.call_ids), strict=True))
            self.server.stop_ids = ids
            return self._tool(payload, "stop_command", {"command_id": ids["target"]})
        receipt = json.loads(messages[-1]["content"])
        if len(messages) == 3:
            assert receipt["cancel_requested"] and receipt["command_id"] == self.server.stop_ids["target"]
            return self._tool(payload, "wait_command", {"command_id": receipt["command_id"]})
        if len(messages) == 4:
            assert receipt["status"] == "cancelled" and receipt["exit_code"] is None
            return self._tool(payload, "wait_command", {"command_id": self.server.stop_ids["sibling"]})
        assert receipt["status"] == "exited" and receipt["exit_code"] == 0
        return self._stream(payload, [{"role": "assistant", "content": "已单独停止"}], "stop")

    def _large_output(self, payload, messages):
        """同一大小的正文在等待期限两侧都完整可读。"""
        if not messages:
            command = "python3 -c 'import sys; sys.stdout.write(chr(120)*102400)'"
            return self._tools(
                payload,
                [
                    ("execute", {"command": command, "wait_seconds": 10}),
                    ("execute", {"command": "sleep 4; " + command, "wait_seconds": 2}),
                ],
            )
        if len(messages) == 2:
            [saved] = [message for message in messages if "/outputs/large_tool_results/" in message["content"]]
            self.server.saved_paths = [saved_receipt_path(saved)]
            [running] = [json.loads(message["content"]) for message in messages if message is not saved]
            assert running["status"] == "running" and running["output"] == ""
            return self._tool(payload, "wait_command", {"command_id": running["command_id"]})
        last = messages[-1]
        self.server.saved_paths.append(saved_receipt_path(last))
        return self._stream(payload, [{"role": "assistant", "content": "已读完整输出"}], "stop")

    def _tool(self, payload, name, arguments, *, call_id=None):
        """发送 OpenAI 原生 function tool call。"""
        self._tools(payload, [(name, arguments)], call_id=call_id)

    def _tools(self, payload, tools, *, call_id=None):
        """将单个命令或并行审批批次交给真实 worker。"""
        calls = [
            {
                "index": index,
                "id": call_id or f"call-{name}-{uuid.uuid4().hex}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for index, (name, arguments) in enumerate(tools)
        ]
        self.server.call_ids = [call["id"] for call in calls]
        self._stream(payload, [{"role": "assistant", "tool_calls": calls}], "tool_calls")

    def _stream(self, payload, deltas, finish):
        """按 OpenAI 流式协议返回模型输出和终止原因。"""
        common = {
            "id": "chatcmpl-container-e2e",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": payload.get("model", "container-chat"),
        }
        events = [
            *({**common, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]} for delta in deltas),
            {
                **common,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        ]
        try:
            send_openai_sse_response(self, events)
        except (BrokenPipeError, ConnectionResetError):
            # 取消测试主动关闭模型流。
            return

    def log_message(self, *_args):
        """replay 不记录模型请求。"""


@pytest.fixture
def replay_server():
    """启动确定性 OpenAI HTTP 服务，并给出 API 容器可达的地址。"""
    server = ThreadingHTTPServer(("0.0.0.0", 0), ReplayHandler)
    server.started = threading.Event()
    server.command_id = None
    server.next_cursor = 0
    server.failure = None
    server.release = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    template = os.getenv("CONTAINER_E2E_REPLAY_URL_TEMPLATE", "http://host.docker.internal:{port}/v1")
    try:
        yield template.format(port=server.server_port), server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def wait_sandbox_idle(client: httpx.AsyncClient, headers: dict, *, expected_backend: str | None = None) -> dict:
    """确认命令已经收尾，允许沙盒继续保温。"""
    async with asyncio.timeout(60):
        while True:
            response = await client.get("/api/user/sandbox", headers=headers)
            assert response.status_code == 200, response.text
            value = response.json()
            assert value.get("backend") in {"container", "cube"}, value
            if expected_backend is not None:
                assert value["backend"] == expected_backend, value
            assert value.get("error") is None, value
            expected = {"not_created", "running"} if value["backend"] == "container" else {"running", "paused"}
            if not value.get("busy") and value.get("state") in expected:
                return value
            await asyncio.sleep(0.25)


@pytest_asyncio.fixture
async def container_agent(replay_server):
    """注册当前测试独占的模型供应商和 Agent。"""
    if not E2E_USERNAME or not E2E_PASSWORD:
        pytest.skip("需要 E2E_USERNAME / E2E_PASSWORD")
    replay_url, replay = replay_server
    base_url = E2E_BASE_URL.rstrip("/")
    provider_id = "container-e2e-" + uuid.uuid4().hex[:8]
    slug = "container-e2e-" + uuid.uuid4().hex[:8]
    async with httpx.AsyncClient(base_url=base_url, timeout=120, trust_env=False) as client:
        login = await client.post("/api/auth/token", data={"username": E2E_USERNAME, "password": E2E_PASSWORD})
        assert login.status_code == 200, login.text
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        try:
            if os.getenv("CONTAINER_E2E_RUNNER_OFFLINE") != "1":
                status = await client.get("/api/user/sandbox", headers=headers)
                assert status.status_code == 200, status.text
                replay.backend = status.json().get("backend")
                assert replay.backend in {"container", "cube"}, status.text

            provider = await client.post(
                "/api/system/model-providers",
                headers=headers,
                json={
                    "provider_id": provider_id,
                    "display_name": "Container E2E replay",
                    "provider_type": "openai",
                    "base_url": replay_url,
                    "api_key": "container-test-key",
                    "capabilities": ["chat"],
                    "enabled_models": [{"id": "container-chat", "display_name": "Container chat", "type": "chat", "source": "manual"}],
                    "is_enabled": True,
                },
            )
            assert provider.status_code == 200, provider.text
            await wait_model_provider_cache()
            agent = await client.post(
                "/api/agent",
                headers=headers,
                json={
                    "name": "Container E2E",
                    "slug": slug,
                    "backend_id": "ChatbotAgent",
                    "visibility": "private",
                    "config_json": {
                        "context": {
                            "model": f"{provider_id}:container-chat",
                            "tools": [],
                            "skills": [],
                            "preload_skills": [],
                            "knowledges": [],
                            "mcps": [],
                        }
                    },
                },
            )
            assert agent.status_code == 200, agent.text
            yield client, headers, slug, replay
        finally:
            replay.release.set()
            try:
                await delete_agent(client, headers, slug)
            except Exception:
                pass
            await client.delete(f"/api/system/model-providers/{provider_id}", headers=headers)


async def start_turn(client, headers, slug, text, *, approval_mode="always_trust"):
    """通过公开 Session API 提交输入并取到 worker 消费的 Run。"""
    response = await client.post(
        "/api/v1/agents/sessions",
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
        json={
            "agent_id": slug,
            "tool_approval_mode": approval_mode,
            "input": text,
            "title": "YUXI_TEST_SESSION_CONTAINER_E2E",
        },
    )
    assert response.status_code == 201, response.text
    return await wait_for_consumed_input(client, headers, response.json()["yuxi"]["receipt"])
