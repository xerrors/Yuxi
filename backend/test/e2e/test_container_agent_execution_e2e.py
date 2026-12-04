"""真实 container 后端的 API/worker/runner E2E。

确定性 OpenAI replay 让真实 worker 创建 Run 并调用 `execute`；宿主文件通过公开
Viewer API 回读，Run 终态后用户沙盒状态必须回到无容器状态。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import asyncpg
import httpx
import pytest
import pytest_asyncio

from test.e2e.conftest import E2E_BASE_URL, E2E_PASSWORD, E2E_USERNAME
from test.e2e.e2e_helpers import archive_public_thread, output_text
from test.support.postgres import postgres_dsn
from test.support.public_api import delete_agent

pytestmark = [pytest.mark.self_managed_resources, pytest.mark.e2e, pytest.mark.asyncio, pytest.mark.timeout(240)]

MARKER = "container-e2e-ok"
COMMAND = (
    "test ! -e /home/user/previous-run && touch /home/user/previous-run "
    f"&& hostname >> containers.txt && printf '{MARKER}' > e2e.txt; pwd; id"
)
DONE = "CONTAINER_E2E_DONE"


READ_INPUT = "READ_ORIGINAL_COMMAND_E2E"
FAILURE = "LONG_COMMAND_TEST_FAILED"
FAILURE_DETAIL = "EARLIER_FAILURE_DETAIL"
READ_OUTPUT_CALL = "call-read-retained-output"
LONG_INPUT = "LONG_COMMAND_E2E"
LONG_COMMAND = (
    "printf 'started\\n'; printf 'once\\n' >> once.txt; sleep 55; printf 'x%.0s' {1..3500}; "
    f"printf '{FAILURE_DETAIL}\\n'; printf 'x%.0s' {{1..15300}}; printf '{FAILURE}\\n' >&2; exit 7"
)
BACKGROUND_TIMEOUT = "BACKGROUND_HARD_TIMEOUT_E2E"
TIMEOUT_INPUT = "LONG_COMMAND_TIMEOUT_E2E"
TIMEOUT_COMMAND = "printf 'before-timeout'; sleep 20; touch timed-out-too-late.txt"
RETRY_BEFORE_RECEIPT = "RETRY_PENDING_EXECUTE_E2E"
CANCEL_INPUT = "LONG_COMMAND_CANCEL_E2E"
CANCEL_COMMAND = "printf 'before-cancel'; printf 'once\\n' >> cancel-started.txt; sleep 100; touch cancelled-too-late.txt"
BATCH_INPUT = "LONG_COMMAND_BATCH_E2E"
APPROVAL_INPUT = "LONG_COMMAND_APPROVAL_E2E"
DENIED_INPUT = "LONG_COMMAND_DENIED_E2E"
EXIT_124_INPUT = "LONG_COMMAND_EXIT_124_E2E"


class ReplayHandler(BaseHTTPRequestHandler):
    """主 Run 返回 execute 工具调用；标题等其它请求返回普通文本。"""

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload.get("messages") or []
        tool_names = {item.get("function", {}).get("name") for item in payload.get("tools") or [] if isinstance(item, dict)}
        markers = (
            READ_INPUT,
            LONG_INPUT,
            TIMEOUT_INPUT,
            BACKGROUND_TIMEOUT,
            CANCEL_INPUT,
            RETRY_BEFORE_RECEIPT,
            BATCH_INPUT,
            APPROVAL_INPUT,
            DENIED_INPUT,
            EXIT_124_INPUT,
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
        if tool_names and scenario and scenario != MARKER:
            try:
                self._commands(payload, scenario, tool_messages)
            except AssertionError as exc:
                self.server.failure = str(exc) or "模型请求偏离预期"
                self.send_error(500, self.server.failure)
            return
        if "execute" in tool_names and MARKER in user_text and not tool_messages:
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call-container-" + uuid.uuid4().hex,
                        "type": "function",
                        "function": {"name": "execute", "arguments": json.dumps({"command": COMMAND})},
                    }
                ],
            }
            finish = "tool_calls"
        elif "execute" in tool_names and MARKER in user_text:
            if self.server.handoff and not self.server.started.is_set():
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
        if not tool_messages:
            if scenario == DENIED_INPUT:
                return self._tool(payload, "wait_command", {"command_id": turn.command_id})
            if scenario == READ_INPUT:
                assert "list_commands" not in {t["function"]["name"] for t in payload["tools"]}
                return self._tool(payload, "wait_command", {})
            if scenario in {BATCH_INPUT, APPROVAL_INPUT, LONG_INPUT}:
                tools = (
                    [
                        ("execute", {"command": "printf 'should-not-start' > parallel-interrupt.txt"}),
                        ("ask_user_question", {"questions": [{"question": "工作目录用哪个名称？"}]}),
                    ]
                    if scenario == BATCH_INPUT
                    else [
                        ("execute", {"command": "printf 'approved' > approved.txt"}),
                        ("execute", {"command": "printf 'rejected' > rejected.txt"}),
                    ]
                )
                if scenario == LONG_INPUT:
                    tools = [("execute", {"command": cmd, "timeout": 120}) for cmd in (LONG_COMMAND, CANCEL_COMMAND)]
                calls = [
                    {
                        "index": index,
                        "id": f"call-{name}-{uuid.uuid4().hex}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                    for index, (name, arguments) in enumerate(tools)
                ]
                return self._stream(payload, [{"role": "assistant", "tool_calls": calls}], "tool_calls")
            commands = {
                TIMEOUT_INPUT: (TIMEOUT_COMMAND, 13),
                BACKGROUND_TIMEOUT: (TIMEOUT_COMMAND.replace("sleep 20", "sleep 90"), 72),
                CANCEL_INPUT: (CANCEL_COMMAND, 90),
                RETRY_BEFORE_RECEIPT: (CANCEL_COMMAND, 90),
                EXIT_124_INPUT: ("printf 'ordinary-exit'; exit 124", 12),
            }
            command, timeout = commands[scenario]
            return self._tool(payload, "execute", {"command": command, "timeout": timeout})

        last = tool_messages[-1]
        if scenario == DENIED_INPUT:
            assert "unavailable in this conversation" in last["content"], last
            return self._stream(payload, [{"role": "assistant", "content": "其他对话的命令不可读取"}], "stop")
        if scenario == EXIT_124_INPUT:
            assert last["content"] == "ordinary-exit\n[Command failed with exit code 124]", last
            return self._stream(payload, [{"role": "assistant", "content": "命令自行退出 124"}], "stop")
        if scenario == APPROVAL_INPUT:
            return self._stream(payload, [{"role": "assistant", "content": "已处理审批"}], "stop")
        if scenario == RETRY_BEFORE_RECEIPT:
            # 旧 worker 可能在接手前已将前台退出结果写入 checkpoint。
            if last["content"] == "before-cancel\n[Command failed with exit code 137]":
                return self._stream(payload, [{"role": "assistant", "content": "原命令已返回退出码 137"}], "stop")
            result = json.loads(last["content"])
            assert result["command_id"] and result["status"] in {"unknown", "exited", "cancelled"}, result
            turn.retry_receipt = result
            text = "原命令结果未知" if result["status"] == "unknown" else f"原命令结束：{result['status']}，退出码 {result['exit_code']}"
            return self._stream(payload, [{"role": "assistant", "content": text}], "stop")
        result = json.loads(last["content"])
        if scenario == READ_INPUT and isinstance(result, list):
            original = next(item for item in result if item["command"] == LONG_COMMAND)
            return self._tool(payload, "wait_command", {"command_id": original["command_id"]}, call_id=READ_OUTPUT_CALL)
        if scenario == CANCEL_INPUT:
            assert result["status"] == "running" and not result["output"], result
            first_request = not turn.started.is_set()
            turn.started.set()
            if first_request and not turn.release.wait(55):
                raise AssertionError("取消测试没有释放模型请求")
            return self._stream(payload, [{"role": "assistant", "content": "已受理"}], "stop")
        if scenario == LONG_INPUT:
            outputs = [json.loads(msg["content"]) for msg in tool_messages]
            assert len(outputs) == 2 and all(item["status"] == "running" for item in outputs), outputs
            assert not any(item["output"] for item in outputs), outputs
            return self._stream(payload, [{"role": "assistant", "content": "测试还在后台运行"}], "stop")
        if scenario == BACKGROUND_TIMEOUT and result["status"] == "running":
            assert len(tool_messages) <= 2, "wait did not eventually return a terminal result"
            return self._tool(payload, "wait_command", {"command_id": result["command_id"]})
        if scenario in {BACKGROUND_TIMEOUT, TIMEOUT_INPUT}:
            if scenario == BACKGROUND_TIMEOUT:
                assert len(tool_messages) == 3, "first wait should return the still-running original command"
            assert result["status"] == "timed_out" and result["exit_code"] is None and "before-timeout" in result["output"], result
            return self._stream(payload, [{"role": "assistant", "content": "命令达到硬超时"}], "stop")
        assert scenario == READ_INPUT and result["command_id"] == turn.command_id
        assert result["status"] == "exited" and result["exit_code"] == 7 and FAILURE in result["output"], result
        assert result["truncated"] and len(result["output"]) == 160 and FAILURE_DETAIL not in result["output"]
        self._stream(payload, [{"role": "assistant", "content": f"测试失败，退出码 7，{FAILURE}"}], "stop")

    def _tool(self, payload, name, arguments, *, call_id=None):
        """发送 OpenAI 原生 function tool call。"""
        call = {
            "index": 0,
            "id": call_id or f"call-{name}-{uuid.uuid4().hex}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        self._stream(payload, [{"role": "assistant", "tool_calls": [call]}], "tool_calls")

    def _stream(self, payload, deltas, finish):
        """实际发送 SSE chunks，可从测试端观测并暂停误报流。"""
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
        chunks = [("data: " + json.dumps(event) + "\n\n").encode() for event in events]
        chunks.append(b"data: [DONE]\n\n")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(sum(map(len, chunks))))
        self.end_headers()
        try:
            for chunk in chunks:
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # 取消测试主动关闭模型流。
            return

    def log_message(self, *_args):
        """replay 不记录模型请求。"""


@pytest.fixture
def replay_server():
    """启动确定性 OpenAI HTTP 服务，并给出 API 容器可达的地址。"""
    server = ThreadingHTTPServer(("0.0.0.0", 0), ReplayHandler)
    server.handoff = False
    server.started = threading.Event()
    server.command_id = None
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


async def wait_terminal(client: httpx.AsyncClient, headers: dict, thread_id: str, turn_id: str) -> dict:
    """等待 Turn 终态并返回持久结果。"""
    async with asyncio.timeout(180):
        while True:
            response = await client.get(f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}", headers=headers)
            assert response.status_code == 200, response.text
            value = response.json()
            if value["status"] in {"completed", "failed", "cancelled"}:
                return value
            await asyncio.sleep(0.1)


async def wait_input(client: httpx.AsyncClient, headers: dict, receipt: dict) -> dict:
    """等待真实 Input 被 worker 领取。"""
    async with asyncio.timeout(90):
        while True:
            response = await client.get(
                f"/api/v1/agents/sessions/{receipt['session_id']}/inputs/{receipt['input_id']}",
                headers=headers,
            )
            assert response.status_code == 200, response.text
            value = response.json()
            if value["status"] == "consumed":
                return value
            assert value["status"] != "cancelled", value
            await asyncio.sleep(0.1)


async def wait_no_container(client: httpx.AsyncClient, headers: dict) -> dict:
    """Run 终态后等待用户沙盒回到无活动容器的状态。"""
    async with asyncio.timeout(60):
        while True:
            response = await client.get("/api/user/sandbox", headers=headers)
            assert response.status_code == 200, response.text
            value = response.json()
            assert value.get("backend") == "container", value
            if not value.get("active_runs") and not value.get("busy") and value.get("state") == "not_created":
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
            status = await client.get("/api/user/sandbox", headers=headers)
            assert status.status_code == 200, status.text
            assert status.json().get("backend") == "container", status.text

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
            await asyncio.sleep(6)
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
    return await wait_input(client, headers, response.json()["yuxi"]["receipt"])


@pytest.mark.parametrize("handoff", [False, True])
async def test_agent_execute_runs_in_ephemeral_container(container_agent, handoff):
    """真实 Agent Run 通过 execute 写文件，Viewer API 回读，容器随终态清理。"""
    client, headers, slug, replay = container_agent
    replay.handoff = handoff
    created = await client.post(
        "/api/v1/agents/sessions",
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
        json={
            "agent_id": slug,
            "tool_approval_mode": "always_trust",
            "input": f"Use the terminal to run exactly this command: `{COMMAND}`. Then reply {DONE}.",
            "title": "YUXI_TEST_SESSION_CONTAINER_E2E",
        },
    )
    assert created.status_code == 201, created.text
    session = created.json()
    thread_id = session["id"]
    consumed = await wait_input(client, headers, session["yuxi"]["receipt"])
    if handoff:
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
    turn = await wait_terminal(client, headers, thread_id, consumed["turn_id"])
    assert turn["status"] == "completed", turn
    output = turn["yuxi"]["output"]
    assert any(part.get("text") == DONE for item in output for part in item.get("content", []) if item.get("type") == "message"), output

    file_response = await client.get(
        "/api/viewer/filesystem/file",
        headers=headers,
        params={"thread_id": thread_id, "path": "/e2e.txt"},
    )
    assert file_response.status_code == 200, file_response.text
    assert file_response.json()["content"] == MARKER
    await wait_no_container(client, headers)
    containers = await client.get(
        "/api/viewer/filesystem/file", headers=headers, params={"thread_id": thread_id, "path": "/containers.txt"}
    )
    assert containers.status_code == 200, containers.text
    identities = containers.json()["content"].splitlines()
    assert len(identities) == len(set(identities)) == (2 if handoff else 1), identities
    connection = await asyncpg.connect(postgres_dsn())
    try:
        runs = await connection.fetch(
            "SELECT id,status,resume_from_run_id,runtime_cleanup_pending FROM agent_runs WHERE thread_id=$1 ORDER BY created_at",
            thread_id,
        )
        assert [row["status"] for row in runs] == (["yielded", "completed"] if handoff else ["completed"])
        assert all(not row["runtime_cleanup_pending"] for row in runs)
        assert turn["yuxi"]["result_run_id"] == runs[-1]["id"]
        if handoff:
            assert runs[1]["resume_from_run_id"] == runs[0]["id"]
    finally:
        await connection.close()


async def viewer_file(client, headers, thread_id, name):
    """通过授权文件边界读回沙盒副作用。"""
    return await client.get("/api/viewer/filesystem/file", headers=headers, params={"thread_id": thread_id, "path": f"/{name}"})


async def test_background_commands_continue_after_turn_and_stop_individually(container_agent, standard_user):
    """第一轮正常结束，下一轮领取真实退出码，手动停止只作用于同对话的指定进程。"""
    client, headers, slug, replay = container_agent
    started = asyncio.get_running_loop().time()
    consumed = await start_turn(client, headers, slug, LONG_INPUT)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    commands_url = f"/api/agent/threads/{thread_id}/commands"
    try:
        first = await wait_terminal(client, headers, thread_id, turn_id)
        assert first["status"] == "completed", replay.failure or first
        assert output_text(first["yuxi"]["output"]) == "测试还在后台运行"
        assert asyncio.get_running_loop().time() - started >= 30
        listing = await client.get(commands_url, headers=headers)
        assert listing.status_code == 200, listing.text
        commands = {item["command"]: item for item in listing.json()}
        assert {cmd["status"] for cmd in commands.values()} == {"running"}
        original = commands[LONG_COMMAND]["command_id"]
        victim = commands[CANCEL_COMMAND]["command_id"]
        assert not any(cmd["output"] for cmd in commands.values()), commands
        replay.command_id = original
        stranger = standard_user["headers"]
        assert (await client.get(commands_url, headers=stranger)).status_code == 404
        assert (await client.post(f"{commands_url}/{original}/stop", headers=stranger)).status_code == 404
        archived = await client.post(f"/api/v1/agents/sessions/{thread_id}/archive", headers=headers)
        assert archived.status_code == 409, archived.text
        stop = await client.post(f"{commands_url}/{victim}/stop", headers=headers)
        assert stop.status_code == 200 and stop.json()["stop_requested"], stop.text
        refreshed = {item["command_id"]: item for item in (await client.get(commands_url, headers=headers)).json()}
        assert refreshed[victim]["stop_requested"]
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
        later = await wait_input(client, headers, response.json())
        assert later["run_id"] != consumed["run_id"]
        answered = await wait_terminal(client, headers, thread_id, later["turn_id"])
        assert answered["status"] == "completed", replay.failure or answered
        assert output_text(answered["yuxi"]["output"]) == f"测试失败，退出码 7，{FAILURE}"
        final = {item["command_id"]: item for item in (await client.get(commands_url, headers=headers)).json()}
        assert final[original]["exit_code"] == 7
        assert final[original]["truncated"] and len(final[original]["output"]) == 1024
        assert FAILURE in final[original]["output"] and FAILURE_DETAIL not in final[original]["output"]
        connection = await asyncpg.connect(postgres_dsn())
        try:
            saved = await connection.fetchval("SELECT output FROM session_commands WHERE id=$1", original)
        finally:
            await connection.close()
        assert saved == final[original]["output"]
        assert final[victim]["status"] == "cancelled", final[victim]
        assert (await viewer_file(client, headers, thread_id, f"outputs/large_tool_results/{READ_OUTPUT_CALL}")).status_code == 404
        assert (await viewer_file(client, headers, thread_id, "once.txt")).json()["content"] == "once\n"
        assert (await viewer_file(client, headers, thread_id, "cancelled-too-late.txt")).status_code == 404
        other = await start_turn(client, headers, slug, DENIED_INPUT)
        try:
            other_id = other["thread_id"]
            denied = await wait_terminal(client, headers, other_id, other["turn_id"])
            assert output_text(denied["yuxi"]["output"]) == "其他对话的命令不可读取"
            rejected = await client.post(f"/api/agent/threads/{other_id}/commands/{victim}/stop", headers=headers)
            assert rejected.status_code == 404
        finally:
            await archive_public_thread(client, headers, other["thread_id"], turn_id=other["turn_id"])
        await wait_no_container(client, headers)
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


@pytest.mark.parametrize(
    ("scenario", "text", "absent"),
    [
        (BACKGROUND_TIMEOUT, "命令达到硬超时", "timed-out-too-late.txt"),
        (TIMEOUT_INPUT, "命令达到硬超时", "timed-out-too-late.txt"),
        (EXIT_124_INPUT, "命令自行退出 124", None),
    ],
)
async def test_execute_distinguishes_hard_timeout_from_shell_exit_124(container_agent, scenario, text, absent):
    """真实硬超时保留已收到的输出，用户命令的退出码 124 保持实际退出。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, scenario)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        turn = await wait_terminal(client, headers, thread_id, turn_id)
        assert turn["status"] == "completed", replay.failure or turn
        assert output_text(turn["yuxi"]["output"]) == text
        await wait_no_container(client, headers)
        if absent:
            file = await viewer_file(client, headers, thread_id, absent)
            assert file.status_code == 404, file.text
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def test_cancel_cleans_command_after_execute_returned_running(container_agent):
    """用户取消已交还模型的执行，保留早期文件且后续写入无法发生。"""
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
        turn = await wait_terminal(client, headers, thread_id, turn_id)
        assert turn["status"] == "cancelled", turn
        await wait_no_container(client, headers)
        start = await viewer_file(client, headers, thread_id, "cancel-started.txt")
        late = await viewer_file(client, headers, thread_id, "cancelled-too-late.txt")
        assert start.status_code == 200 and late.status_code == 404, (start.text, late.text)
    finally:
        replay.release.set()
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


@pytest.mark.parametrize("before_receipt", [False, True], ids=["after-receipt", "before-receipt"])
async def test_retried_worker_does_not_replay_a_claimed_model_command(container_agent, before_receipt):
    """在持久许可与文件写入已发生时，接手 worker 从原 checkpoint 完成同轮，文件只写一次。"""
    from yuxi.infrastructure.postgres.manager import pg_manager
    from yuxi.infrastructure.postgres.models import load_models
    from yuxi.infrastructure.redis.queue import close_queue_clients, get_arq_pool
    from yuxi.modules.agents.services.leases import release_run_lease_for_retry

    load_models()
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, RETRY_BEFORE_RECEIPT if before_receipt else CANCEL_INPUT)
    thread_id, turn_id, run_id = consumed["thread_id"], consumed["turn_id"], consumed["run_id"]
    try:
        if before_receipt:
            async with asyncio.timeout(25):
                while (await viewer_file(client, headers, thread_id, "cancel-started.txt")).status_code != 200:
                    await asyncio.sleep(0.1)
        else:
            assert await asyncio.to_thread(replay.started.wait, 70), replay.failure
        pg = await asyncpg.connect(postgres_dsn())
        try:
            owner = await pg.fetchval("SELECT worker_id FROM agent_runs WHERE id=$1 AND status='running'", run_id)
            assert owner and await release_run_lease_for_retry(run_id, owner)
            queue = await get_arq_pool()
            # 使用独立的投递 ID 模拟旧消费者尚在收尾时收到的重复工作。
            assert await queue.enqueue_job("process_agent_run", run_id, _job_id=f"e2e-retry:{run_id}")
            turn = await wait_terminal(client, headers, thread_id, turn_id)
            assert turn["status"] == "completed", turn
            if before_receipt:
                receipt = getattr(replay, "retry_receipt", None)
                saved = await pg.fetchrow("SELECT id,status,exit_code FROM session_commands WHERE run_id=$1", run_id)
                if receipt is None:
                    assert (saved["status"], saved["exit_code"]) == ("exited", 137)
                    assert output_text(turn["yuxi"]["output"]) == "原命令已返回退出码 137"
                else:
                    assert receipt["command_id"] == saved["id"]
                    if receipt["status"] == "unknown":
                        assert receipt["exit_code"] is None and output_text(turn["yuxi"]["output"]) == "原命令结果未知"
                    else:
                        assert (receipt["status"], receipt["exit_code"]) == (saved["status"], saved["exit_code"])
                        assert output_text(turn["yuxi"]["output"]) == f"原命令结束：{saved['status']}，退出码 {saved['exit_code']}"
            else:
                assert output_text(turn["yuxi"]["output"]) == "已受理"
            row = await pg.fetchrow("SELECT status, error_type FROM agent_runs WHERE id=$1", run_id)
            assert dict(row) == {"status": "completed", "error_type": None}
            assert await pg.fetchval("SELECT count(*) FROM agent_run_attempts WHERE run_id=$1", run_id) == 2
            assert await pg.fetchval("""SELECT count(*) FROM session_commands WHERE run_id=$1""", run_id) == 1
        finally:
            await pg.close()
            await close_queue_clients()
            await pg_manager.close()
        await wait_no_container(client, headers)
        start = await viewer_file(client, headers, thread_id, "cancel-started.txt")
        late = await viewer_file(client, headers, thread_id, "cancelled-too-late.txt")
        assert start.status_code == 200 and start.json()["content"] == "once\n", start.text
        assert late.status_code == 404, late.text
    finally:
        replay.release.set()
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def test_execute_in_initial_interrupt_batch_does_not_launch(container_agent):
    """初次并行工具批次可创建用户等待点，execute 在同批明确拒绝启动。"""
    client, headers, slug, _ = container_agent
    consumed = await start_turn(client, headers, slug, BATCH_INPUT)
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        waitpoint = await wait_for_action(client, headers, thread_id, turn_id)
        assert waitpoint["questions"][0]["question"] == "工作目录用哪个名称？"
        await wait_no_container(client, headers)
        side_effect = await viewer_file(client, headers, thread_id, "parallel-interrupt.txt")
        assert side_effect.status_code == 404, side_effect.text
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)


async def wait_for_action(client, headers, thread_id, turn_id):
    """读取当前 Turn 持久化的人工等待点。"""
    async with asyncio.timeout(30):
        while True:
            response = await client.get(f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}", headers=headers)
            assert response.status_code == 200, response.text
            turn = response.json()
            if turn["status"] == "requires_action":
                return turn["yuxi"]["waitpoint"]
            assert turn["status"] not in {"failed", "completed", "cancelled"}, turn
            await asyncio.sleep(0.1)


async def test_mixed_approval_resumes_only_approved_execute(container_agent):
    """同一模型批次含拒绝结果时，获批准的命令仍正常执行。"""
    client, headers, slug, replay = container_agent
    consumed = await start_turn(client, headers, slug, APPROVAL_INPUT, approval_mode="default")
    thread_id, turn_id = consumed["thread_id"], consumed["turn_id"]
    try:
        waitpoint = await wait_for_action(client, headers, thread_id, turn_id)
        first, second = waitpoint["calls"]
        assert first["call_id"] != second["call_id"]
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
                            "decisions": [
                                {"call_id": first["call_id"], "decision": "approve"},
                                {"call_id": second["call_id"], "decision": "reject"},
                            ],
                        },
                    }
                ],
            },
        )
        assert response.status_code == 202, response.text
        turn = await wait_terminal(client, headers, thread_id, turn_id)
        assert turn["status"] == "completed", replay.failure or turn
        approved = await viewer_file(client, headers, thread_id, "approved.txt")
        rejected = await viewer_file(client, headers, thread_id, "rejected.txt")
        assert approved.status_code == 200 and approved.json()["content"] == "approved", approved.text
        assert rejected.status_code == 404, rejected.text
    finally:
        await archive_public_thread(client, headers, thread_id, turn_id=turn_id)
