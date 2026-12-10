"""通过真实 worker 流、PostgreSQL 与 Web Thread 接口验证会话模型统计。"""

import json
import time
from http.server import BaseHTTPRequestHandler
from uuid import uuid4

import asyncpg
import pytest

from test.e2e.e2e_helpers import (
    archive_public_thread,
    create_lifecycle_agent,
    create_public_thread,
    delete_agent,
    output_text,
    postgres_dsn,
    public_message,
    register_replay_provider,
    wait_for_consumed_input,
    wait_for_terminal_turn,
)
from test.support.openai_replay_server import serve_replay_handler

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.self_managed_resources, pytest.mark.timeout(90)]


class MetricsReplayHandler(BaseHTTPRequestHandler):
    """发送分隔的前导、生成帧和迟到的 usage。"""

    def do_POST(self):  # noqa: N802
        """每次请求独立提供时序与输出用量。"""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["stream"] and request["stream_options"]["include_usage"]
        text = request["messages"][-1]["content"]
        gap, tokens = (0.20, 12) if "first metrics" in text else (0.40, 18)
        base = {"id": "chatcmpl-metrics", "object": "chat.completion.chunk", "created": 1, "model": request["model"]}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delay, delta, finish in [
            (0, {"role": "assistant", "content": ""}, None),
            (0.35, {"content": "Replay "}, None),
            (gap, {"content": "answer"}, None),
            (0, {}, "stop"),
        ]:
            time.sleep(delay)
            self.send_event({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
        time.sleep(0.65)
        self.send_event({**base, "choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": tokens, "total_tokens": 8 + tokens}})
        self.send_event("[DONE]")

    def send_event(self, payload):
        """立即 flush 单个 SSE 事件。"""
        data = payload if isinstance(payload, str) else json.dumps(payload)
        self.wfile.write(f"data: {data}\n\n".encode())
        self.wfile.flush()

    def log_message(self, format, *args):
        """隐藏合成服务的常规访问日志。"""


async def test_session_metrics_from_completed_streams(e2e_client, e2e_headers, standard_user):
    """同会话聚合不同窗口，回读最终消息并验证 Web 会话边界。"""
    provider = f"ci-stream-metrics-{uuid4().hex[:8]}"
    other_provider = f"{provider}-other"
    model_spec = f"{provider}:deterministic-chat"
    other_model = f"{other_provider}:deterministic-chat"
    slug = thread = empty = None
    uid = (await e2e_client.get("/api/auth/me", headers=e2e_headers)).json()["uid"]
    with serve_replay_handler(MetricsReplayHandler) as url:
        try:
            assert await register_replay_provider(e2e_client, e2e_headers, base_url=url, provider_id=provider)
            assert await register_replay_provider(e2e_client, e2e_headers, base_url=url, provider_id=other_provider)
            slug = await create_lifecycle_agent(e2e_client, e2e_headers, uid, model_spec=model_spec)
            thread = await create_public_thread(e2e_client, e2e_headers, slug, tag="model-metrics")
            empty = await create_public_thread(e2e_client, e2e_headers, slug, tag="empty-model-metrics")
            path = f"/api/agent/threads/{thread}/model-metrics"
            run_ids = []
            calls = [
                ("first metrics", model_spec, 0.20, 12),
                ("second metrics", model_spec, 0.40, 18),
                ("other metrics", other_model, 0.40, 18),
            ]
            for text, spec, _, _ in calls:
                response = await e2e_client.post(
                    f"/api/v1/agents/sessions/{thread}/events",
                    headers={**e2e_headers, "Idempotency-Key": str(uuid4())},
                    json={
                        "events": [
                            {
                                "type": "agent.session.input.message",
                                "input": [public_message(text)],
                                "yuxi": {"mode": "follow_up", "model": spec},
                            }
                        ]
                    },
                )
                assert response.status_code == 202, response.text
                consumed = await wait_for_consumed_input(e2e_client, e2e_headers, response.json())
                turn = await wait_for_terminal_turn(e2e_client, e2e_headers, thread, consumed["turn_id"])
                assert turn["status"] == "completed", turn
                assert output_text(turn["yuxi"]["output"]) == "Replay answer"
                run_ids.append(turn["yuxi"]["result_run_id"])

            connection = await asyncpg.connect(postgres_dsn())
            try:
                rows = await connection.fetch(
                    "SELECT run_id, message_type, extra_metadata->'model_stream_metrics' AS metrics "
                    "FROM messages WHERE run_id = ANY($1::text[]) AND role = 'assistant'",
                    run_ids,
                )
            finally:
                await connection.close()
            assert len(rows) == len(calls) and all(row["message_type"] == "text" for row in rows)
            samples = {row["run_id"]: json.loads(row["metrics"]) for row in rows}
            for run_id, (_, spec, gap, tokens) in zip(run_ids, calls, strict=True):
                sample = samples[run_id]
                assert sample["model_spec"] == spec
                assert 300 <= sample["ttft_ns"] / 1e6 < 1100
                assert sample["generation_ns"] / 1e9 == pytest.approx(gap, abs=0.12)
                assert sample["output_tokens"] == tokens

            def aggregate(*run_ids):
                """从各次真实采样计算 HTTP 统计预期。分母含 TTFT，止于最后一帧生成。"""
                measured = [samples[run_id] for run_id in run_ids]
                count = len(measured)
                tokens = sum(item["output_tokens"] for item in measured)
                generation = sum(item["generation_ns"] for item in measured)
                window = sum(item["ttft_ns"] + item["generation_ns"] for item in measured)
                assert window > generation
                return {
                    "average_ttft_ms": pytest.approx(sum(item["ttft_ns"] for item in measured) / (count * 1e6)),
                    "ttft_samples": count,
                    "output_tokens_per_second": pytest.approx(tokens * 1e9 / window),
                    "tps_samples": count,
                }

            result = await e2e_client.get(path, headers=e2e_headers)
            assert result.status_code == 200, result.text
            assert result.json() == {
                "models": {
                    model_spec: aggregate(*run_ids[:2]),
                    other_model: aggregate(run_ids[2]),
                },
                "summary": aggregate(*run_ids),
            }
            state = await e2e_client.get(f"/api/v1/agents/sessions/{thread}/state", headers=e2e_headers)
            assert state.status_code == 200, state.text
            usage_models = state.json()["agent_state"]["token_usage"]["thread"]["models"].values()
            assert {bucket["model"]["configured_model_spec"] for bucket in usage_models} == {model_spec, other_model}

            no_samples = await e2e_client.get(f"/api/agent/threads/{empty}/model-metrics", headers=e2e_headers)
            assert no_samples.status_code == 200, no_samples.text
            assert no_samples.json() == {
                "models": {},
                "summary": {
                    "average_ttft_ms": None,
                    "ttft_samples": 0,
                    "output_tokens_per_second": None,
                    "tps_samples": 0,
                },
            }

            # 用有真实 usage 和耗时的旧形状验证缺样。
            connection = await asyncpg.connect(postgres_dsn())
            try:
                await connection.execute(
                    "UPDATE messages SET extra_metadata = (extra_metadata::jsonb - 'model_stream_metrics')::json "
                    "WHERE run_id = ANY($1::text[]) AND role = 'assistant'",
                    run_ids,
                )
            finally:
                await connection.close()
            legacy = await e2e_client.get(path, headers=e2e_headers)
            assert legacy.status_code == 200, legacy.text
            assert legacy.json() == no_samples.json()

            denied = await e2e_client.get(path, headers=standard_user["headers"])
            assert denied.status_code == 404, denied.text
        finally:
            for thread_id in (thread, empty):
                if thread_id:
                    await archive_public_thread(e2e_client, e2e_headers, thread_id)
            if slug:
                await delete_agent(e2e_client, e2e_headers, slug)
            for provider_id in (provider, other_provider):
                removed = await e2e_client.delete(f"/api/system/model-providers/{provider_id}", headers=e2e_headers)
                assert removed.status_code in {200, 404}, removed.text
