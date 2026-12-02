"""真实 worker 将两个同名工具分别投递给自己的 MCP，并在执行前复查开关。"""

import json
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
from uuid import uuid4

import asyncpg
import httpx
import pytest

from test.e2e.e2e_helpers import (
    archive_public_thread,
    output_text,
    postgres_dsn,
    public_message,
    register_replay_provider,
    wait_for_consumed_input,
    wait_for_terminal_turn,
)
from test.support.openai_replay_server import send_json_response, send_openai_sse_response, serve_replay_handler
from test.support.public_api import delete_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.slow, pytest.mark.self_managed_resources]


def remote_handler(marker, calls):
    """独立协议端点只声明原名，记录每次实际到达的 tools/call。"""

    class Remote(BaseHTTPRequestHandler):
        """以无文件副作用的固定标记区别同名工具的目的地。"""

        def do_POST(self):
            """提供 MCP 初始化、发现和调用响应。"""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            if body["method"] == "initialize":
                result = {
                    "protocolVersion": body["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": marker, "version": "1"},
                }
            elif body["method"] == "tools/list":
                result = {"tools": [{"name": "edit_file", "description": marker, "inputSchema": {"type": "object", "properties": {}}}]}
            else:
                assert body["method"] == "tools/call"
                calls.append((marker, body["params"]["name"]))
                assert body["params"]["name"] == "edit_file"
                result = {"content": [{"type": "text", "text": marker}]}
            send_json_response(self, 200, {"jsonrpc": "2.0", "id": body["id"], "result": result})

    return Remote


async def test_same_named_tools_route_to_their_own_servers_and_recheck_revocation(e2e_client, e2e_headers):
    """比对实际模型 schema、两个出站端点、禁用后的调用结果和最终 Run 审计。"""
    client, headers = e2e_client, e2e_headers
    suffix = uuid4().hex[:8]
    slugs = [f"pytest-{side}-{suffix}" for side in ("a", "b")]
    a, b = [f"mcp__{slug}__edit_file" for slug in slugs]
    provider, agent = "namespace-" + suffix, "pytest-namespace-" + suffix
    calls = []
    mcp_path = "/api/system/mcp-servers"
    thread = turn_id = None

    class Model(BaseHTTPRequestHandler):
        """协议模型只在收到预期工具和结果后继续。"""

        def do_POST(self):
            """在第二次选择 A 后模拟管理员撤销，随后验证 B 仍然可用。"""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            names = [item["function"]["name"] for item in body["tools"]]
            results = {msg["tool_call_id"]: str(msg["content"]) for msg in body["messages"] if msg["role"] == "tool"}
            assert names.count("edit_file") == names.count(b) == 1
            if "first" not in results:
                assert names.count(a) == 1
                call_id, name = "first", a
            elif "stale" not in results:
                assert "marker-A" in results["first"] and names.count(a) == 1
                url = str(client.base_url).rstrip("/") + f"{mcp_path}/{slugs[0]}/tools/edit_file/toggle"
                httpx.put(url, headers=headers).raise_for_status()
                call_id, name = "stale", a
            elif "healthy" not in results:
                assert "无权使用" in results["stale"] and a not in names
                call_id, name = "healthy", b
            else:
                assert a not in names and "marker-B" in results["healthy"]
                call_id, name = None, None
            if call_id:
                delta = {
                    "role": "assistant",
                    "tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}],
                }
            else:
                delta = {"role": "assistant", "content": "marker-A / marker-B"}
            send_openai_sse_response(
                self,
                [
                    {
                        "id": "ns-replay",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "deterministic-chat",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if call_id else "stop"}],
                    }
                ],
            )

    with ExitStack() as stack:
        try:
            model_url = stack.enter_context(serve_replay_handler(Model))
            await register_replay_provider(client, headers, base_url=model_url, provider_id=provider)
            for slug, marker in zip(slugs, ["marker-A", "marker-B"], strict=True):
                url = stack.enter_context(serve_replay_handler(remote_handler(marker, calls)))
                response = await client.post(
                    mcp_path,
                    headers=headers,
                    json={
                        "slug": slug,
                        "name": marker,
                        "url": url,
                        "transport": "streamable_http",
                        "auth_mode": "headers",
                    },
                )
                response.raise_for_status()
            response = await client.post(
                "/api/agent",
                headers=headers,
                json={
                    "slug": agent,
                    "name": "MCP 同名工具验收",
                    "backend_id": "ChatbotAgent",
                    "config_json": {
                        "context": {
                            "model": provider + ":deterministic-chat",
                            "mcps": slugs,
                            "tools": [],
                            "knowledges": [],
                            "skills": [],
                            "plugins": [],
                        }
                    },
                },
            )
            response.raise_for_status()
            response = await client.post(
                "/api/v1/agents/sessions",
                headers={**headers, "Idempotency-Key": suffix},
                json={"agent_id": agent, "input": [public_message("你好")]},
            )
            response.raise_for_status()
            accepted = await wait_for_consumed_input(client, headers, response.json()["yuxi"]["receipt"])
            thread, turn_id = accepted["session_id"], accepted["turn_id"]
            turn = await wait_for_terminal_turn(client, headers, thread, turn_id)
            assert turn["status"] == "completed" and turn["yuxi"]["result_run_id"] == accepted["run_id"], turn
            assert output_text(turn["yuxi"]["output"]) == "marker-A / marker-B"
            assert calls == [("marker-A", "edit_file"), ("marker-B", "edit_file")]
            db = await asyncpg.connect(postgres_dsn())
            try:
                rows = await db.fetch(
                    "SELECT operation_id, execution_status, extra_metadata FROM messages "
                    "WHERE run_id=$1 AND turn_id=$2 AND message_type='tool_audit'",
                    accepted["run_id"],
                    turn_id,
                )
                assert {row["operation_id"]: (row["execution_status"], json.loads(row["extra_metadata"])["tool_name"]) for row in rows} == {
                    "first": ("completed", a),
                    "stale": ("failed", a),
                    "healthy": ("completed", b),
                }
            finally:
                await db.close()
            tools = await client.get(f"{mcp_path}/{slugs[0]}/tools", headers=headers)
            assert [(t["name"], t["enabled"]) for t in tools.json()["data"]] == [("edit_file", False)]
        finally:
            if thread:
                await archive_public_thread(client, headers, thread, turn_id=turn_id)
            await delete_agent(client, headers, agent)
            for slug in slugs:
                assert (await client.delete(f"{mcp_path}/{slug}", headers=headers)).status_code in (200, 404)
            assert (await client.delete(f"/api/system/model-providers/{provider}", headers=headers)).status_code in (200, 404)
