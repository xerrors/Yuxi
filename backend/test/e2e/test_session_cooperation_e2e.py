"""真实 API、worker、checkpoint 和共享沙盒的 Session 协作链。"""

import asyncio
import json
import os
import sys
import uuid
from contextlib import aclosing

import asyncpg
import pytest
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from test.e2e.e2e_helpers import (
    archive_public_thread,
    create_public_thread,
    delete_agent,
    iter_public_thread_events,
    output_text,
    postgres_dsn,
    wait_for_consumed_input,
    wait_for_terminal_turn,
)
from test.e2e.e2e_helpers import (
    create_lifecycle_agent as _agent,
)
from test.e2e.e2e_helpers import (
    public_message as _message,
)
from test.e2e.e2e_helpers import (
    register_replay_provider as _provider,
)
from test.live_api_cleanup import (
    cleanup_test_chat_resources,
    delete_test_session_resources,
    make_test_session_title,
    validate_test_runs_terminal,
)
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.redis import close_async_redis_client
from yuxi.modules.agents.runtime.workspace_files import WorkspaceFileBackend
from yuxi.modules.system.options import system_options
from yuxi.modules.system.repositories.options import get_option
from yuxi.modules.system.services.options import invalidate_option_cache
from yuxi.modules.workspace.paths import user_workspace_dir

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.slow, pytest.mark.timeout(240)]
OUTPUT = "DETERMINISTIC_AGENT_E2E_OK"
MODEL = "cooperation-replay:deterministic-chat"
TARGET_MODEL = "cooperation-target-replay:deterministic-chat"
COOPERATION_PLUGIN = "session-cooperation"
SUMMARY_PROMPT = "COOPERATION_SUMMARY_FIXTURE\n{messages}"


@pytest.mark.parametrize(
    "parallel_question,select_agent,cancel_wait",
    [(False, False, False), (True, False, False), (False, True, False), (True, False, True), (False, False, True)],
)
async def test_sessions_use_public_state_and_shared_sandbox(e2e_client, e2e_headers, parallel_question, select_agent, cancel_wait):
    """根工具创建普通会话，结果通过持久等待返回，文件在同一 Project 中。"""
    me = await e2e_client.get("/api/auth/me", headers=e2e_headers)
    uid = me.json()["uid"]
    status = await e2e_client.get("/api/user/sandbox", headers=e2e_headers)
    assert status.status_code == 200, status.text
    sandbox_backend = status.json().get("backend")
    assert sandbox_backend in {"cube", "container"}
    await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id="cooperation-replay")
    slug = await _agent(
        e2e_client,
        e2e_headers,
        uid,
        model_spec=MODEL,
        plugins=[COOPERATION_PLUGIN],
        tools=["ask_user_question"] if parallel_question or cancel_wait else [],
        system_prompt_suffix="COOP_PARENT_CONFIG",
        summary_prompt=SUMMARY_PROMPT,
    )
    target_slug = None
    if select_agent:
        await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id="cooperation-target-replay")
        target_slug = await _agent(
            e2e_client,
            e2e_headers,
            uid,
            model_spec=TARGET_MODEL,
            tools=["ask_user_question"],
            system_prompt_suffix="COOP_TARGET_CONFIG",
            summary_prompt=SUMMARY_PROMPT,
        )
        updated = await e2e_client.put(f"/api/agent/{target_slug}", headers=e2e_headers, json={"description": "COOP_TARGET_ROLE"})
        assert updated.status_code == 200, updated.text
    thread_id = turn_id = workdir = None
    conn = await asyncpg.connect(postgres_dsn())
    try:
        created = await e2e_client.post(
            "/api/v1/agents/sessions",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "agent_id": slug,
                "title": make_test_session_title("session-cooperation"),
                "agent": {"model": MODEL},
                "tool_approval_mode": "always_trust",
            },
        )
        assert created.status_code == 201, created.text
        thread_id = created.json()["id"]
        root = await conn.fetchrow(
            "SELECT s.project_id, p.workdir_path FROM sessions s JOIN projects p ON p.id=s.project_id WHERE s.thread_id=$1",
            thread_id,
        )
        workdir = root["workdir_path"]
        path = f"/home/user/workspace/{workdir}/cooperation.txt"
        probe_name = f"cooperation-shared-{uuid.uuid4().hex}"
        # 取消分支提前返回，使用随测试 Project 一起清除的探针。
        runtime_probe = (
            f"/tmp/{probe_name}" if sandbox_backend == "cube" and not cancel_wait else f"/home/user/workspace/{workdir}/{probe_name}"
        )
        question_marker = " PARALLEL_QUESTION" if parallel_question else ""
        selection_marker = f" SELECT_AGENT:{target_slug}" if select_agent else ""
        hold_marker = " COOP_HOLD_CHILD_WAIT" if cancel_wait else ""
        accepted = await e2e_client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "events": [
                    {
                        "type": "agent.session.input.message",
                        "input": [
                            _message(
                                f"{OUTPUT} PRIVATE_ROOT_HISTORY COOPERATION_ROOT:{path} "
                                f"COOP_RUNTIME:{runtime_probe}{question_marker}{selection_marker}{hold_marker}"
                            )
                        ],
                        "yuxi": {"mode": "follow_up", "tool_approval_mode": "always_trust"},
                    }
                ]
            },
        )
        assert accepted.status_code == 202, accepted.text
        turn_id = (await wait_for_consumed_input(e2e_client, e2e_headers, accepted.json()))["turn_id"]
        # 包含父子执行与周期协作恢复，恢复相位可额外等待一分钟。
        async with asyncio.timeout(180):
            while True:
                response = await e2e_client.get(f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}", headers=e2e_headers)
                assert response.status_code == 200, response.text
                turn = response.json()
                if (
                    (parallel_question or cancel_wait)
                    and turn["status"] == ("requires_action" if parallel_question else "in_progress")
                    and (turn["yuxi"]["waitpoint"] or {}).get("kind") == ("answer" if parallel_question else "cooperation")
                ):
                    await _assert_thread_activity(
                        e2e_client,
                        e2e_headers,
                        thread_id,
                        "requires_action" if parallel_question else "in_progress",
                    )
                    if cancel_wait:
                        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
                        async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as saver:
                            before = await saver.aget_tuple(config)
                            prior_messages = list(before.checkpoint["channel_values"]["messages"])
                            for _, channel, values in before.pending_writes or []:
                                if channel == "messages":
                                    prior_messages.extend(values if isinstance(values, list) else [values])
                            completed = [message for message in prior_messages if isinstance(message, ToolMessage)]
                            assert any(message.tool_call_id == "create-worker" for message in completed)
                            cancelled = await e2e_client.post(
                                f"/api/v1/agents/sessions/{thread_id}/events",
                                headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
                                json={"events": [{"type": "agent.session.input.cancel", "yuxi": {"turn_id": turn_id}}]},
                            )
                            assert cancelled.status_code == 202, cancelled.text
                            snapshot = await e2e_client.get(f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}", headers=e2e_headers)
                            assert snapshot.json()["status"] == "cancelled", snapshot.text
                            after = await saver.aget_tuple(config)
                            messages = after.checkpoint["channel_values"]["messages"]
                            assert all(message in messages for message in completed)
                            assert any(
                                isinstance(message, ToolMessage)
                                and message.tool_call_id == ("parallel-question" if parallel_question else "wait-worker")
                                and message.content == "[已取消]"
                                for message in messages
                            )
                            assert not any(channel == "__interrupt__" for _, channel, _ in after.pending_writes or [])
                        assert await conn.fetchval("SELECT result_run_id FROM agent_turns WHERE id=$1", turn_id) is None
                        return
                    resumed = await e2e_client.post(
                        f"/api/v1/agents/sessions/{thread_id}/events",
                        headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
                        json={
                            "events": [
                                {
                                    "type": "yuxi.session.input.resume",
                                    "turn_id": turn_id,
                                    "waitpoint_id": turn["yuxi"]["waitpoint"]["id"],
                                    "response": {
                                        "type": "answer",
                                        "answers": [{"question_id": "confirm", "answer": "继续"}],
                                    },
                                }
                            ]
                        },
                    )
                    assert resumed.status_code == 202, resumed.text
                if turn["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.2)
        assert turn["status"] == "completed", turn
        assert output_text(turn["yuxi"]["output"]) == OUTPUT
        assert await conn.fetchval("SELECT count(*) FROM sessions WHERE parent_thread_id=$1", thread_id) == 1
        child = await conn.fetchrow("SELECT * FROM sessions WHERE parent_thread_id=$1", thread_id)
        assert child and child["status"] == "active"
        assert child["tree_root_thread_id"] == thread_id and child["project_id"] == root["project_id"]
        run = await conn.fetchrow("SELECT * FROM agent_runs WHERE thread_id=$1 ORDER BY execution_seq LIMIT 1", child["thread_id"])
        assert run["run_type"] == "chat" and run["runtime_scope_id"] == thread_id and run["status"] == "completed"
        snapshot = json.loads(child["config_snapshot"])
        payload = json.loads(run["input_payload"])
        assert json.loads(run["manifest"])["model"]["spec"] == (TARGET_MODEL if select_agent else MODEL)
        assert child["agent_id"] == run["agent_slug"] == (target_slug if select_agent else slug)
        assert payload["context_snapshot"]["model"] == (TARGET_MODEL if select_agent else MODEL)
        assert payload["context_snapshot"]["tool_approval_mode"] == "always_trust"
        assert "model_spec" not in payload and "tool_approval_mode" not in payload
        if select_agent:
            assert snapshot["plugins"] == []
            assert not await conn.fetchval("SELECT count(*) FROM sessions WHERE parent_thread_id=$1", child["thread_id"])
            assert "COOP_TARGET_CONFIG" in snapshot["system_prompt"]
            assert "COOP_PARENT_CONFIG" not in snapshot["system_prompt"]
            assert snapshot["tools"] == ["present_artifacts", "ask_user_question"]
        else:
            assert "COOP_PARENT_CONFIG" in snapshot["system_prompt"]
        state = await e2e_client.get(f"/api/v1/agents/sessions/{thread_id}/state", headers=e2e_headers)
        assert state.status_code == 200, state.text
        member = next(s for s in state.json()["agent_state"]["cooperation"]["sessions"] if s["session_id"] == child["thread_id"])
        assert "output" not in member
        if not select_agent:
            assert member["result_run_id"] == run["id"]
        assert (user_workspace_dir(uid) / root["workdir_path"] / "cooperation.txt").read_text() == "cooperation verified"
        child_turn = await e2e_client.get(f"/api/v1/agents/sessions/{child['thread_id']}/turns/{run['turn_id']}", headers=e2e_headers)
        assert child_turn.status_code == 200 and output_text(child_turn.json()["yuxi"]["output"]) == OUTPUT
        assert json.loads(child["config_snapshot"])["system_prompt"].count("用户工作区 agents/AGENTS.md") == 0
        if select_agent:
            async with asyncio.timeout(30):
                while True:
                    delivery = await conn.fetchrow(
                        "SELECT i.kind, i.turn_id, m.extra_metadata->>'cooperation_sender_thread_id' AS sender "
                        "FROM agent_inputs i JOIN messages m ON m.source_input_id=i.id "
                        "WHERE i.thread_id=$1 AND m.content='PASSIVE_MEMBER_TASK'",
                        child["thread_id"],
                    )
                    if delivery:
                        break
                    await asyncio.sleep(0.1)
            assert delivery["kind"] == "steer" and delivery["sender"] == thread_id
            assert delivery["turn_id"] != run["turn_id"]
            received = await wait_for_terminal_turn(e2e_client, e2e_headers, child["thread_id"], delivery["turn_id"])
            assert received["status"] == "completed", received
            assert output_text(received["yuxi"]["output"]) == "PASSIVE_MEMBER_INPUT_OK"
        backend = WorkspaceFileBackend(uid=uid, workdir_path=root["workdir_path"])
        missing_path = path + ".missing.txt"
        for read_result in [await asyncio.to_thread(backend.read, missing_path), await backend.aread(missing_path)]:
            assert read_result.error == f"File '{missing_path}' not found"
            assert "ResponseFileReadResult" not in read_result.error and "validation errors" not in read_result.error
        assert (await asyncio.to_thread(backend.write, missing_path, "write then read verified")).error is None
        for read_result in [await asyncio.to_thread(backend.read, missing_path), await backend.aread(missing_path)]:
            assert read_result.error is None and read_result.file_data["content"] == "write then read verified"
        if sandbox_backend == "cube":
            vm_id = await conn.fetchval("SELECT sandbox_id FROM user_sandboxes WHERE uid=$1", uid)
            assert vm_id
        # 两种后端都保留 Project 文件；持久 VM 额外保留同一 /tmp 与执行身份。
        for target in (thread_id, child["thread_id"]):
            compressed = await e2e_client.post(f"/api/v1/agents/sessions/{target}/compress", headers=e2e_headers)
            assert compressed.status_code == 200, compressed.text
            preserved = await backend.aread(path)
            assert preserved.error is None and preserved.file_data["content"] == "cooperation verified"
            if sandbox_backend == "cube":
                assert await conn.fetchval("SELECT sandbox_id FROM user_sandboxes WHERE uid=$1", uid) == vm_id
        if sandbox_backend == "cube":
            # 通过 Agent 的正式执行入口从压缩后的原 VM 读出并清理临时文件。
            event = {
                "type": "agent.session.input.message",
                "input": [_message(f"COOP_CHECK_PRESERVED:{probe_name}")],
                "yuxi": {"mode": "follow_up", "tool_approval_mode": "always_trust"},
            }
            followup = await e2e_client.post(
                f"/api/v1/agents/sessions/{thread_id}/events",
                headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
                json={"events": [event]},
            )
            assert followup.status_code == 202, followup.text
            turn_id = (await wait_for_consumed_input(e2e_client, e2e_headers, followup.json()))["turn_id"]
            checked = await wait_for_terminal_turn(e2e_client, e2e_headers, thread_id, turn_id)
            assert checked["status"] == "completed" and output_text(checked["yuxi"]["output"]) == "COOP_PRESERVED_OK", checked
            assert await conn.fetchval("SELECT sandbox_id FROM user_sandboxes WHERE uid=$1", uid) == vm_id
        else:
            async with asyncio.timeout(30):
                while True:
                    status = await e2e_client.get("/api/user/sandbox", headers=e2e_headers)
                    assert status.status_code == 200, status.text
                    state = status.json()
                    assert state["backend"] == "container", state
                    assert state["error"] is None, state
                    # 命令结束后，会话容器仍可保温以复用临时状态。
                    if not state["busy"] and state["state"] in {"running", "not_created"}:
                        break
                    await asyncio.sleep(0.1)

    finally:
        await conn.close()
        if thread_id:
            members = await e2e_client.get(f"/api/v1/agents/sessions/{thread_id}/state", headers=e2e_headers)
            assert members.status_code == 200, members.text
            for member in members.json()["agent_state"]["cooperation"]["sessions"]:
                if member["session_id"] != thread_id:
                    await archive_public_thread(e2e_client, e2e_headers, member["session_id"], turn_id=member["turn_id"])
            await archive_public_thread(e2e_client, e2e_headers, thread_id, turn_id=turn_id)
        await delete_agent(e2e_client, e2e_headers, slug)
        if target_slug is not None:
            await delete_agent(e2e_client, e2e_headers, target_slug)


@pytest.mark.self_managed_resources
@pytest.mark.parametrize("cooperation_limit", [("max_cooperation_concurrency", 2)], indirect=True, ids=["2"])
@pytest.mark.parametrize("wait_mode", ["targeted", "any"])
async def test_wait_keeps_exact_results_across_runs(e2e_client, e2e_headers, cooperation_limit, wait_mode):
    """两个子任务分次结束，目标等待按 ID 恢复，默认等待逐次返回新结果。"""
    me = await e2e_client.get("/api/auth/me", headers=e2e_headers)
    assert me.status_code == 200, me.text
    uid = me.json()["uid"]
    provider_id = f"cooperation-parallel-{uuid.uuid4().hex[:8]}"
    model = f"{provider_id}:deterministic-chat"
    slug = root_id = root_turn = None
    gates = []
    conn = await asyncpg.connect(postgres_dsn())

    def release_gate(path):
        """原子发布跨进程解除信号。"""
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text("released")
        temporary.replace(path)

    try:
        await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id=provider_id)
        slug = await _agent(e2e_client, e2e_headers, uid, model_spec=model, plugins=[COOPERATION_PLUGIN], summary_prompt=SUMMARY_PROMPT)
        created = await e2e_client.post(
            "/api/v1/agents/sessions",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"agent_id": slug, "title": make_test_session_title("cooperation-parallel-wait"), "tool_approval_mode": "always_trust"},
        )
        assert created.status_code == 201, created.text
        root_id = created.json()["id"]
        workdir = await conn.fetchval(
            "SELECT p.workdir_path FROM sessions s JOIN projects p ON p.id=s.project_id WHERE s.thread_id=$1", root_id
        )
        gate_name = f"parallel-wait-{uuid.uuid4().hex}"
        gates = [user_workspace_dir(uid) / workdir / f"{gate_name}-{index}" for index in range(2)]
        gate_path = f"/home/user/workspace/{workdir}/{gate_name}"
        accepted = await e2e_client.post(
            f"/api/v1/agents/sessions/{root_id}/events",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "events": [
                    {
                        "type": "agent.session.input.message",
                        "input": [_message(f"COOP_PARALLEL_WAIT_ROOT PRIVATE_ROOT_HISTORY WAIT_MODE:{wait_mode} WAIT_GATE:{gate_path}")],
                        "yuxi": {"mode": "follow_up", "tool_approval_mode": "always_trust"},
                    }
                ]
            },
        )
        assert accepted.status_code == 202, accepted.text
        root_turn = (await wait_for_consumed_input(e2e_client, e2e_headers, accepted.json()))["turn_id"]
        async with asyncio.timeout(60):
            while True:
                waiting = await conn.fetchrow("SELECT status,current_run_id,waitpoint FROM agent_turns WHERE id=$1", root_turn)
                assert waiting["status"] not in {"completed", "failed", "cancelled"}, dict(waiting)
                if waiting["status"] == "waiting":
                    waitpoint = json.loads(waiting["waitpoint"])
                    assert waitpoint["kind"] == "cooperation", waitpoint
                    assert len(waitpoint["waits"]) == (2 if wait_mode == "targeted" else 1), waitpoint
                    if all(path.with_name(path.name + "-started").exists() for path in gates):
                        break
                await asyncio.sleep(0.1)
        entries = waitpoint["waits"]
        children = await conn.fetch(
            "SELECT s.thread_id,s.title,i.id AS input_id,i.turn_id FROM sessions s "
            "JOIN agent_inputs i ON i.thread_id=s.thread_id WHERE s.parent_thread_id=$1 ORDER BY s.title",
            root_id,
        )
        assert [child["title"] for child in children] == ["parallel0", "parallel1"]
        if wait_mode == "targeted":
            assert {entry["target_turn_id"] for entry in entries} == {child["turn_id"] for child in children}
        else:
            (initial_entry,) = entries
        assert await conn.fetchval("SELECT status FROM agent_runs WHERE id=$1", waiting["current_run_id"]) == "interrupted"
        state = await e2e_client.get(f"/api/v1/agents/sessions/{root_id}/state", headers=e2e_headers)
        assert state.status_code == 200, state.text
        assert {entry["interrupt_id"]: entry for entry in state.json()["interrupt"]["waits"]} == {
            entry["interrupt_id"]: entry for entry in entries
        }
        async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as saver:
            checkpoint = await saver.aget_tuple({"configurable": {"thread_id": root_id, "checkpoint_ns": ""}})
            pending_ids = {item.id for _, channel, items in checkpoint.pending_writes or [] if channel == "__interrupt__" for item in items}
            assert pending_ids == {entry["interrupt_id"] for entry in entries}

        release_gate(gates[0])
        first = await wait_for_terminal_turn(e2e_client, e2e_headers, children[0]["thread_id"], children[0]["turn_id"], timeout=60)
        assert first["status"] == "completed" and output_text(first["yuxi"]["output"]) == "PARALLEL_CHILD_RESULT_0", first
        async with asyncio.timeout(90):
            while True:
                partial = await conn.fetchrow("SELECT status,current_run_id,waitpoint FROM agent_turns WHERE id=$1", root_turn)
                assert partial["status"] not in {"completed", "failed", "cancelled"}, dict(partial)
                if partial["status"] == "waiting" and partial["current_run_id"] != waiting["current_run_id"]:
                    (remaining,) = json.loads(partial["waitpoint"])["waits"]
                    break
                await asyncio.sleep(0.1)
        if wait_mode == "targeted":
            assert remaining == next(entry for entry in entries if entry["target_turn_id"] == children[1]["turn_id"])
            entries_by_result = [next(entry for entry in entries if entry["target_turn_id"] == child["turn_id"]) for child in children]
        else:
            assert remaining["interrupt_id"] != initial_entry["interrupt_id"]
            entries_by_result = [initial_entry, remaining]
        assert not gates[1].exists()
        release_gate(gates[1])
        final = await wait_for_terminal_turn(e2e_client, e2e_headers, root_id, root_turn, timeout=120)
        assert final["status"] == "completed" and output_text(final["yuxi"]["output"]) == OUTPUT, final
        runs = await conn.fetch(
            "SELECT id,status,run_type,input_message_id FROM agent_runs WHERE turn_id=$1 ORDER BY created_at", root_turn
        )
        assert [(run["run_type"], run["status"]) for run in runs] == [
            ("chat", "interrupted"),
            ("resume", "interrupted"),
            ("resume", "completed"),
        ]
        persisted = await conn.fetchrow("SELECT waitpoint,result_run_id FROM agent_turns WHERE id=$1", root_turn)
        assert json.loads(persisted["waitpoint"] or "null") is None
        assert persisted["result_run_id"] == runs[-1]["id"]
        responses = {}
        for run in runs[1:]:
            metadata = json.loads(await conn.fetchval("SELECT extra_metadata FROM messages WHERE id=$1", run["input_message_id"]))
            assert len(metadata["resume"]) == 1 and not responses.keys() & metadata["resume"].keys()
            responses.update(metadata["resume"])
        assert set(responses) == {entry["interrupt_id"] for entry in entries_by_result}
        for index, (child, entry) in enumerate(zip(children, entries_by_result)):
            resumed = responses[entry["interrupt_id"]]
            assert resumed["reason"] == "results_ready", resumed
            completed = [item for item in resumed["results"] if item["terminal"]]
            assert [(item["input_id"], item["turn_id"], item["output"]) for item in completed] == [
                (child["input_id"], child["turn_id"], f"PARALLEL_CHILD_RESULT_{index}")
            ]
            pending = [item["input_id"] for item in resumed["results"] if not item["terminal"]]
            assert pending == ([children[1]["input_id"]] if wait_mode == "any" and index == 0 else [])
        async with AsyncPostgresSaver.from_conn_string(postgres_dsn()) as saver:
            checkpoint = await saver.aget_tuple({"configurable": {"thread_id": root_id, "checkpoint_ns": ""}})
            assert not any(channel == "__interrupt__" for _, channel, _ in checkpoint.pending_writes or [])
            completed = {
                message.tool_call_id for message in checkpoint.checkpoint["channel_values"]["messages"] if isinstance(message, ToolMessage)
            }
            assert {"parallel-wait-0", "parallel-wait-1", "parallel-wait-empty"} <= completed
        streamed = []
        async with asyncio.timeout(15), aclosing(iter_public_thread_events(e2e_client, e2e_headers, root_id)) as events:
            async for event in events:
                streamed.append(event)
                if event["type"] == "agent.session.turn.completed" and event["turn_id"] == root_turn:
                    break
        assert streamed[-1]["yuxi"]["run_id"] == runs[-1]["id"]
        assert {
            event["yuxi"]["run_id"]
            for event in streamed
            if event["type"] == "yuxi.session.run.settled" and event["status"] == "interrupted"
        } == {run["id"] for run in runs[:-1]}
        await validate_test_runs_terminal({root_id, *(child["thread_id"] for child in children)})
    finally:
        body_error = sys.exception()
        for path in gates:
            release_gate(path)
        try:
            if root_id:
                members = await conn.fetch(
                    "SELECT s.thread_id,(SELECT t.id FROM agent_turns t WHERE t.thread_id=s.thread_id "
                    "ORDER BY t.created_at DESC LIMIT 1) AS turn_id "
                    "FROM sessions s WHERE s.tree_root_thread_id=$1 ORDER BY s.id DESC",
                    root_id,
                )
                for member in members:
                    await archive_public_thread(e2e_client, e2e_headers, member["thread_id"], turn_id=member["turn_id"])
                await validate_test_runs_terminal({member["thread_id"] for member in members})
            if slug:
                await delete_agent(e2e_client, e2e_headers, slug)
            removed = await e2e_client.delete(f"/api/system/model-providers/{provider_id}", headers=e2e_headers)
            assert removed.status_code in {200, 404}, removed.text
        except Exception as cleanup_error:
            if body_error is not None:
                body_error.add_note(f"测试清理另有失败: {cleanup_error}")
                raise body_error from cleanup_error
            raise
        finally:
            await conn.close()
            for path in gates:
                path.unlink(missing_ok=True)
                path.with_name(path.name + "-started").unlink(missing_ok=True)


@pytest.mark.self_managed_resources
async def test_wait_resumes_for_user_and_session_messages(e2e_client, e2e_headers):
    """两次消息分别补齐同一 Turn 的等待调用，成员任务始终未结束。"""
    me = await e2e_client.get("/api/auth/me", headers=e2e_headers)
    me.raise_for_status()
    provider_id = f"cooperation-wake-{uuid.uuid4().hex[:8]}"
    uid = me.json()["uid"]
    slug = root_id = root_turn = None
    conn = await asyncpg.connect(postgres_dsn())

    async def send(thread_id, event):
        """经正式入口发送用户输入或回答。"""
        response = await e2e_client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [event]},
        )
        assert response.status_code == 202, response.text
        return response.json()

    async def waiting(after_run=None):
        """读取父轮次等待点，确保测试消息到达时目标仍在等待。"""
        async with asyncio.timeout(90):
            while True:
                turn = await conn.fetchrow("SELECT status,current_run_id,waitpoint FROM agent_turns WHERE id=$1", root_turn)
                assert turn["status"] not in {"completed", "failed", "cancelled"}, dict(turn)
                if turn["status"] == "waiting" and turn["current_run_id"] != after_run:
                    assert json.loads(turn["waitpoint"])["kind"] == "cooperation"
                    return turn["current_run_id"]
                await asyncio.sleep(0.1)

    async def answer_member_question(question_id):
        """在成员提出对应问题后恢复该成员的原轮次。"""
        async with asyncio.timeout(60):
            while True:
                child = await conn.fetchrow(
                    "SELECT t.thread_id,t.id,t.waitpoint FROM agent_turns t JOIN sessions s ON t.thread_id=s.thread_id "
                    "WHERE s.parent_thread_id=$1 AND t.waitpoint->'questions'->0->>'question_id'=$2",
                    root_id,
                    question_id,
                )
                if child:
                    break
                await asyncio.sleep(0.1)
        await send(
            child["thread_id"],
            {
                "type": "yuxi.session.input.resume",
                "turn_id": child["id"],
                "waitpoint_id": json.loads(child["waitpoint"])["id"],
                "response": {"type": "answer", "answers": [{"question_id": question_id, "answer": "发送"}]},
            },
        )
        return child["thread_id"]

    try:
        await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id=provider_id)
        slug = await _agent(
            e2e_client,
            e2e_headers,
            uid,
            model_spec=f"{provider_id}:deterministic-chat",
            plugins=[COOPERATION_PLUGIN],
            tools=["ask_user_question"],
            summary_prompt=SUMMARY_PROMPT,
        )
        root_id = await create_public_thread(e2e_client, e2e_headers, slug, tag="cooperation-message-wake")
        receipt = await send(
            root_id,
            {
                "type": "agent.session.input.message",
                "input": [_message("WAKE_PARENT_TASK")],
                "yuxi": {"tool_approval_mode": "always_trust"},
            },
        )
        root_turn = (await wait_for_consumed_input(e2e_client, e2e_headers, receipt))["turn_id"]
        first = await waiting()
        correction = await send(root_id, {"type": "agent.session.input.message", "input": [_message("WAKE_USER_CORRECTION")]})
        second = await waiting(after_run=first)
        consumed = await wait_for_consumed_input(e2e_client, e2e_headers, correction)
        assert consumed["turn_id"] == root_turn

        member_id = await answer_member_question("queue")
        async with asyncio.timeout(60):
            while True:
                queued = await conn.fetchrow(
                    "SELECT id,kind,status,turn_id FROM agent_inputs WHERE thread_id=$1 "
                    "AND messages->0->'content'->0->>'text'='WAKE_MEMBER_FOLLOWUP'",
                    root_id,
                )
                if queued:
                    break
                await asyncio.sleep(0.1)
        assert (queued["kind"], queued["status"], queued["turn_id"]) == ("follow_up", "pending", None)
        assert await waiting() == second
        await answer_member_question("steer")
        final = await wait_for_terminal_turn(e2e_client, e2e_headers, root_id, root_turn, timeout=120)
        assert final["status"] == "completed" and output_text(final["yuxi"]["output"]) == OUTPUT, final
        delivery = await conn.fetchrow(
            "SELECT i.kind, i.status, i.turn_id, r.resume_from_run_id, m.extra_metadata->>'cooperation_sender_thread_id' AS sender "
            "FROM agent_inputs i JOIN messages m ON m.source_input_id=i.id "
            "JOIN agent_runs r ON r.id=i.consumed_run_id WHERE i.thread_id=$1 AND m.content='WAKE_MEMBER_NOTE'",
            root_id,
        )
        assert delivery and (delivery["kind"], delivery["status"], delivery["turn_id"]) == ("steer", "consumed", root_turn)
        assert delivery["sender"] == member_id and delivery["resume_from_run_id"] == second
        async with asyncio.timeout(30):
            while (followup_turn := await conn.fetchval("SELECT turn_id FROM agent_inputs WHERE id=$1", queued["id"])) is None:
                await asyncio.sleep(0.1)
        assert followup_turn != root_turn
        later_turn = await wait_for_terminal_turn(e2e_client, e2e_headers, root_id, followup_turn)
        assert later_turn["status"] == "completed" and output_text(later_turn["yuxi"]["output"]) == "WAKE_FOLLOWUP_OK"
    finally:
        try:
            if root_id:
                members = await conn.fetch(
                    "SELECT s.thread_id,s.project_id,p.workdir_path, "
                    "(SELECT id FROM agent_turns WHERE thread_id=s.thread_id ORDER BY created_at DESC LIMIT 1) AS turn_id "
                    "FROM sessions s JOIN projects p ON p.id=s.project_id "
                    "WHERE s.tree_root_thread_id=$1 ORDER BY s.parent_thread_id NULLS LAST",
                    root_id,
                )
                for member in members:
                    await archive_public_thread(e2e_client, e2e_headers, member["thread_id"], turn_id=member["turn_id"])
                ids = {member["thread_id"] for member in members}
                await validate_test_runs_terminal(ids)
                projects = {member["project_id"] for member in members}
                await delete_test_session_resources({(uid, members[0]["workdir_path"]): projects}, ids, projects)
            if slug:
                await delete_agent(e2e_client, e2e_headers, slug)
            removed = await e2e_client.delete(f"/api/system/model-providers/{provider_id}", headers=e2e_headers)
            assert removed.status_code in {200, 404}, removed.text
        finally:
            await conn.close()


@pytest.mark.parametrize("stop_tree", [False, True])
@pytest.mark.parametrize("cooperation_limit", [("max_cooperation_concurrency", 4)], indirect=True, ids=["4"])
async def test_full_tree_capacity_control_and_sibling_tools(e2e_client, e2e_headers, stop_tree, actors, cooperation_limit):
    """真实 worker 满槽等待推进；兄弟工具与持久整树控制不串轮次。"""
    from yuxi.modules.agents.services.cooperation import reconcile_stopped_trees

    await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id="cooperation-replay")
    # list_sessions 按账户列出历史记录；独立身份把本例列表固定在当前六名成员内。
    e2e_headers = actors["identities"]["admin0"]["headers"]
    me = await e2e_client.get("/api/auth/me", headers=e2e_headers)
    slug = await _agent(
        e2e_client,
        e2e_headers,
        me.json()["uid"],
        model_spec=MODEL,
        plugins=[COOPERATION_PLUGIN],
        summary_prompt=SUMMARY_PROMPT,
        summary_tool_result_token_limit=4096,
        bound_skill=True,
    )
    conn = await asyncpg.connect(postgres_dsn())
    root_id = root_turn = gate_file = workdir = None

    async def event(thread_id, payload, *, already_dequeued_ok=False):
        """通过真实公开入口提交独立输入或控制。"""
        result = await e2e_client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [payload]},
        )
        # 清理时，worker 可能已领取从队列快照中读到的输入；归档仍会等待执行收敛。
        if already_dequeued_ok and result.status_code == 409 and result.json() == {"detail": "Input 已被领取或取消"}:
            return None
        assert result.status_code == 202, result.text
        return result.json()

    try:
        created = await e2e_client.post(
            "/api/v1/agents/sessions",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "agent_id": slug,
                "title": make_test_session_title("cooperation-capacity"),
                "agent": {"model": MODEL},
                "tool_approval_mode": "always_trust",
            },
        )
        assert created.status_code == 201, created.text
        root_id = created.json()["id"]
        workdir = await conn.fetchval(
            "SELECT p.workdir_path FROM sessions s JOIN projects p ON p.id=s.project_id WHERE s.thread_id=$1", root_id
        )
        gate_file = user_workspace_dir(me.json()["uid"]) / workdir / "capacity-release"
        gate_path = f"/home/user/workspace/{workdir}/capacity-release"
        accepted = await event(
            root_id,
            {
                "type": "agent.session.input.message",
                "input": [_message(f"COOP_CAPACITY_ROOT PRIVATE_ROOT_HISTORY CAP_GATE:{gate_path}")],
                "yuxi": {"mode": "follow_up", "tool_approval_mode": "always_trust"},
            },
        )
        root_turn = (await wait_for_consumed_input(e2e_client, e2e_headers, accepted))["turn_id"]
        async with asyncio.timeout(90):
            while True:
                observed = await conn.fetchrow(
                    "SELECT (SELECT count(*) FROM agent_runs WHERE runtime_scope_id=$1 "
                    "AND status IN ('running','cancel_requested') AND worker_id IS NOT NULL) AS active, "
                    "(SELECT status='waiting' FROM agent_turns WHERE id=$2) AS waiting, "
                    "(SELECT count(*) FROM agent_runs WHERE runtime_scope_id=$1 AND thread_id<>$1 "
                    "AND status='running' AND worker_id IS NOT NULL) AS children",
                    root_id,
                    root_turn,
                )
                assert observed["active"] <= 4
                if observed["children"] == 4 and observed["waiting"]:
                    break
                await asyncio.sleep(0.05)
        await _assert_thread_activity(e2e_client, e2e_headers, root_id, "in_progress")
        members = await conn.fetch(
            "SELECT thread_id,title FROM sessions WHERE tree_root_thread_id=$1 ORDER BY id",
            root_id,
        )
        assert len(members) == 6
        assert await conn.fetchval("SELECT count(*) FROM sessions WHERE uid=$1", me.json()["uid"]) == 6
        ready_file = gate_file.with_name(gate_file.name + "-ready")
        if not stop_tree:
            ready_file.write_text("released")
        queued = None
        if stop_tree:
            queued = await event(
                root_id,
                {
                    "type": "agent.session.input.message",
                    "input": [_message("COOP_CAPACITY_FOLLOWUP")],
                    "yuxi": {"mode": "follow_up", "tool_approval_mode": "always_trust"},
                },
            )
            assert queued["turn_id"] is None
            await event(root_id, {"type": "yuxi.session.tree.stop"})
            # 独立测试进程重读持久停止意图，与真实 worker 同时重复执行恢复。
            pg_manager.initialize()
            try:
                await reconcile_stopped_trees()
                await reconcile_stopped_trees()
            finally:
                await pg_manager.close()
            gate_file.write_text("released")
            ready_file.write_text("released")
        async with asyncio.timeout(90):
            while True:
                active = await conn.fetchval(
                    "SELECT count(*) FROM agent_runs WHERE runtime_scope_id=$1 "
                    "AND status IN ('running','cancel_requested') AND worker_id IS NOT NULL",
                    root_id,
                )
                assert active <= 4
                turns = await conn.fetch(
                    "SELECT id,status,thread_id FROM agent_turns WHERE thread_id=ANY($1::varchar[])",
                    [m["thread_id"] for m in members],
                )
                if turns and all(t["status"] in {"completed", "failed", "cancelled"} for t in turns):
                    break
                await asyncio.sleep(0.1)
        assert not any(t["status"] == "failed" for t in turns), turns
        if stop_tree:
            assert all(t["status"] == "cancelled" for t in turns)
            assert await conn.fetchval("SELECT stopped FROM session_cooperation_runtimes WHERE tree_root_thread_id=$1", root_id)
            assert await conn.fetchval(
                "SELECT bool_and(s.queue_paused = EXISTS("
                "SELECT 1 FROM agent_inputs i WHERE i.thread_id=s.thread_id AND i.status='pending')) "
                "FROM sessions s WHERE s.tree_root_thread_id=$1",
                root_id,
            )
            assert await conn.fetchval("SELECT status FROM agent_inputs WHERE id=$1", queued["input_id"]) == "pending"
            await _assert_thread_activity(e2e_client, e2e_headers, root_id, "cancelled")
            await event(root_id, {"type": "yuxi.session.tree.continue"})
            async with asyncio.timeout(60):
                while True:
                    resumed = await conn.fetchrow("SELECT turn_id,status FROM agent_inputs WHERE id=$1", queued["input_id"])
                    if (
                        resumed["turn_id"]
                        and await conn.fetchval("SELECT status FROM agent_turns WHERE id=$1", resumed["turn_id"]) == "completed"
                    ):
                        break
                    await asyncio.sleep(0.1)
            assert resumed["turn_id"] != root_turn
            assert await conn.fetchval("SELECT status FROM agent_turns WHERE id=$1", root_turn) == "cancelled"
        else:
            victim = next(m for m in members if m["title"] == "worker4")
            recipient = next(m for m in members if m["title"] == "worker1")
            assert next(t for t in turns if t["thread_id"] == victim["thread_id"])["status"] == "cancelled"
            async with asyncio.timeout(30):
                while True:
                    deliveries = await conn.fetch(
                        "SELECT i.kind, i.turn_id, m.content FROM agent_inputs i JOIN messages m ON m.source_input_id=i.id "
                        "WHERE i.thread_id=$1 AND m.content IN ('SIBLING_INFORMATION', 'COOP_CAPACITY_FOLLOWUP')",
                        recipient["thread_id"],
                    )
                    if len(deliveries) == 2:
                        break
                    await asyncio.sleep(0.1)
            assert {delivery["content"]: delivery["kind"] for delivery in deliveries} == {
                "SIBLING_INFORMATION": "steer",
                "COOP_CAPACITY_FOLLOWUP": "follow_up",
            }
            for recipient_turn in {delivery["turn_id"] for delivery in deliveries}:
                result = await wait_for_terminal_turn(e2e_client, e2e_headers, recipient["thread_id"], recipient_turn)
                assert result["status"] == "completed", result
            assert all(t["status"] == "completed" for t in turns if t["thread_id"] != victim["thread_id"])
    finally:
        body_error = sys.exception()
        if gate_file is not None:
            gate_file.write_text("released")
            gate_file.with_name(gate_file.name + "-ready").write_text("released")
        try:
            if root_id:
                state = await e2e_client.get(f"/api/v1/agents/sessions/{root_id}/state", headers=e2e_headers)
                assert state.status_code == 200, state.text
                for member in reversed(state.json()["agent_state"]["cooperation"]["sessions"]):
                    queue = await e2e_client.get(f"/api/v1/agents/sessions/{member['session_id']}/queue", headers=e2e_headers)
                    assert queue.status_code == 200, queue.text
                    for pending in queue.json()["inputs"]:
                        await event(
                            member["session_id"],
                            {"type": "yuxi.session.input.cancel_input", "input_id": pending["input_id"]},
                            already_dequeued_ok=True,
                        )
                    try:
                        await archive_public_thread(e2e_client, e2e_headers, member["session_id"], turn_id=member["turn_id"])
                    except TimeoutError as error:
                        diagnostic = await asyncpg.connect(postgres_dsn())
                        try:
                            blockers = await diagnostic.fetch(
                                "SELECT id,status,worker_id,runtime_cleanup_pending FROM agent_runs "
                                "WHERE thread_id=$1 AND (status NOT IN "
                                "('completed','failed','cancelled','interrupted') "
                                "OR runtime_cleanup_pending)",
                                member["session_id"],
                            )
                            pending = await diagnostic.fetch(
                                "SELECT id,status,turn_id FROM agent_inputs WHERE thread_id=$1 AND status='pending'",
                                member["session_id"],
                            )
                        finally:
                            await diagnostic.close()
                        error.add_note(f"Archive blockers: session={member['session_id']}, runs={blockers}, pending={pending}")
                        raise
            await delete_agent(e2e_client, e2e_headers, slug)
            await cleanup_test_chat_resources(e2e_client, e2e_headers, owner_uid=str(me.json()["uid"]))
            assert await conn.fetchval("SELECT count(*) FROM sessions WHERE uid=$1", me.json()["uid"]) == 0
            if workdir:
                assert not (user_workspace_dir(me.json()["uid"]) / workdir).exists()
        except Exception as cleanup_error:
            if body_error is not None:
                body_error.add_note(f"测试清理另有失败: {cleanup_error}")
                raise body_error from cleanup_error
            raise
        finally:
            await conn.close()


async def _assert_thread_activity(client, headers, thread_id, expected):
    """真实 HTTP 查看不改变 Turn 等待，列表与快照保持同一活动投影。"""
    detail = await client.get(f"/api/v1/agents/sessions/{thread_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    viewed = await client.post(f"/api/v1/agents/sessions/{thread_id}/viewed", headers=headers)
    assert viewed.status_code == 200, viewed.text
    for snapshot in (detail.json(), viewed.json()):
        assert snapshot["status"] == expected, snapshot
    listed = await client.get("/api/v1/agents/sessions", headers=headers, params={"limit": 100})
    assert listed.status_code == 200, listed.text
    thread = next(item for item in listed.json()["data"] if item["id"] == thread_id)
    assert thread["status"] == expected, thread


@pytest.fixture
async def cooperation_limit(request, e2e_client, e2e_headers):
    """通过配置接口设置用例所需的限制，退出时恢复原始字段。"""
    field, limit = request.param
    load_models()
    try:
        async with pg_manager.get_async_session_context() as db:
            original = (await get_option(db, system_options.key)).value
        try:
            changed = await e2e_client.post("/api/system/config/update", headers=e2e_headers, json={field: limit})
            assert changed.status_code == 200, changed.text
            yield
        finally:
            # 生效值可能来自默认值或上限截断，需恢复数据库中原有的字段状态。
            async with pg_manager.get_async_session_context() as db:
                record = await get_option(db, system_options.key, for_update=True)
                restored = dict(record.value)
                if field in original:
                    restored[field] = original[field]
                else:
                    restored.pop(field, None)
                record.value = restored
            await invalidate_option_cache(system_options.key)
    finally:
        await close_async_redis_client()
        await pg_manager.close()


@pytest.mark.parametrize("cooperation_limit", [("max_cooperation_depth", 2)], indirect=True, ids=["2"])
async def test_worker_rejects_third_cooperation_depth_and_commits_only_allowed_members(e2e_client, e2e_headers, cooperation_limit):
    """真实 API、worker 与工具执行拒绝第三层，回读会话和输入确认无副作用。"""
    me = (await e2e_client.get("/api/auth/me", headers=e2e_headers)).json()
    await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id="cooperation-replay")
    slug = await _agent(e2e_client, e2e_headers, me["uid"], model_spec=MODEL, plugins=[COOPERATION_PLUGIN], tools=[])
    thread_id = turn_id = None
    conn = await asyncpg.connect(postgres_dsn())
    try:
        created = await e2e_client.post(
            "/api/v1/agents/sessions",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"agent_id": slug, "title": make_test_session_title("cooperation-depth"), "tool_approval_mode": "always_trust"},
        )
        assert created.status_code == 201, created.text
        thread_id = created.json()["id"]
        accepted = await e2e_client.post(
            f"/api/v1/agents/sessions/{thread_id}/events",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [{"type": "agent.session.input.message", "input": [_message(f"{OUTPUT} COOP_DEPTH:0")]}]},
        )
        assert accepted.status_code == 202, accepted.text
        turn_id = (await wait_for_consumed_input(e2e_client, e2e_headers, accepted.json()))["turn_id"]
        async with asyncio.timeout(180):
            while True:
                turn = (await e2e_client.get(f"/api/v1/agents/sessions/{thread_id}/turns/{turn_id}", headers=e2e_headers)).json()
                if turn["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.5)
        assert turn["status"] == "completed", turn
        assert output_text(turn["yuxi"]["output"]) == OUTPUT
        rows = await conn.fetch("SELECT thread_id, parent_thread_id FROM sessions WHERE tree_root_thread_id=$1 ORDER BY id", thread_id)
        assert [row["parent_thread_id"] for row in rows] == [None, thread_id, rows[1]["thread_id"]]
        count = await conn.fetchval("SELECT count(*) FROM agent_inputs WHERE thread_id=ANY($1::text[])", [row["thread_id"] for row in rows])
        assert count == 3
        statuses = await conn.fetch("SELECT status FROM agent_turns WHERE thread_id=ANY($1::text[])", [row["thread_id"] for row in rows])
        assert {row["status"] for row in statuses} == {"completed"}
        denied = await conn.fetchval(
            "SELECT count(*) FROM messages m "
            "JOIN sessions s ON s.id=m.session_record_id WHERE s.tree_root_thread_id=$1 "
            "AND m.message_type='tool_audit' AND m.extra_metadata->>'tool_name'='create_session' "
            "AND m.execution_status='failed' "
            "AND coalesce(m.extra_metadata->>'error_message',m.content,'') LIKE '%协作深度 3%'",
            thread_id,
        )
        assert denied == 1
    finally:
        await conn.close()
        if thread_id:
            state = await e2e_client.get(f"/api/v1/agents/sessions/{thread_id}/state", headers=e2e_headers)
            for member in state.json()["agent_state"]["cooperation"]["sessions"]:
                if member["session_id"] != thread_id:
                    await archive_public_thread(e2e_client, e2e_headers, member["session_id"], turn_id=member["turn_id"])
            await archive_public_thread(e2e_client, e2e_headers, thread_id, turn_id=turn_id)
        await delete_agent(e2e_client, e2e_headers, slug)


@pytest.mark.self_managed_resources
@pytest.mark.parametrize("different_project", [False, True])
async def test_independent_root_cooperation_uses_real_worker_and_persisted_origins(e2e_client, e2e_headers, different_project, actors):
    """跨树投递后读取原轮及最近答复，从 HTTP 和数据库核对结果归属。"""
    await _provider(e2e_client, e2e_headers, base_url=os.environ["COOPERATION_REPLAY_URL"], provider_id="cooperation-replay")
    e2e_headers = actors["identities"]["admin0"]["headers"]
    me = await e2e_client.get("/api/auth/me", headers=e2e_headers)
    uid = me.json()["uid"]
    slug = await _agent(
        e2e_client, e2e_headers, uid, model_spec=MODEL, plugins=[COOPERATION_PLUGIN], summary_tool_result_token_limit=4096, bound_skill=True
    )
    root_id = target_id = turn_id = None
    conn = await asyncpg.connect(postgres_dsn())
    try:
        response = await e2e_client.post(
            "/api/v1/agents/sessions",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={
                "agent_id": slug,
                "title": make_test_session_title("user-scope-cooperation"),
                "agent": {"model": MODEL},
                "tool_approval_mode": "always_trust",
            },
        )
        assert response.status_code == 201, response.text
        root_id = response.json()["id"]
        marker = "USER_SCOPE_ROOT PRIVATE_ROOT_HISTORY"
        if different_project:
            other = await e2e_client.post(
                "/api/v1/agents/sessions",
                headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
                json={
                    "agent_id": slug,
                    "title": make_test_session_title("cross-project-target"),
                    "agent": {"model": MODEL},
                    "tool_approval_mode": "always_trust",
                },
            )
            assert other.status_code == 201, other.text
            target_id = other.json()["id"]
            marker += f" USER_SCOPE_EXISTING:{target_id}"
        accepted = await e2e_client.post(
            f"/api/v1/agents/sessions/{root_id}/events",
            headers={**e2e_headers, "Idempotency-Key": str(uuid.uuid4())},
            json={"events": [{"type": "agent.session.input.message", "input": [_message(marker)], "yuxi": {"mode": "follow_up"}}]},
        )
        assert accepted.status_code == 202, accepted.text
        turn_id = (await wait_for_consumed_input(e2e_client, e2e_headers, accepted.json()))["turn_id"]
        terminal = await wait_for_terminal_turn(e2e_client, e2e_headers, root_id, turn_id, timeout=180)
        assert terminal["status"] == "completed", terminal
        assert output_text(terminal["yuxi"]["output"]) == OUTPUT
        if different_project:
            target = await conn.fetchrow("SELECT * FROM sessions WHERE thread_id=$1", target_id)
        else:
            target = await conn.fetchrow(
                "SELECT * FROM sessions WHERE created_by_run_id IN (SELECT id FROM agent_runs WHERE thread_id=$1)", root_id
            )
        assert target is not None and target["parent_thread_id"] is None
        assert await conn.fetchval("SELECT count(*) FROM sessions WHERE uid=$1", uid) == 2
        target_id = target["thread_id"]
        assert target["tree_root_thread_id"] == target_id and target_id != root_id
        root_project = await conn.fetchval("SELECT project_id FROM sessions WHERE thread_id=$1", root_id)
        assert (target["project_id"] != root_project) == different_project
        if different_project:
            source_path = await conn.fetchval("SELECT workdir_path FROM projects WHERE id=$1", root_project)
            target_path = await conn.fetchval("SELECT workdir_path FROM projects WHERE id=$1", target["project_id"])
            assert (user_workspace_dir(uid) / target_path / "cooperation-target-only.txt").read_text() == "TARGET_PROJECT_VERIFIED"
            assert not (user_workspace_dir(uid) / source_path / "cooperation-target-only.txt").exists()
        inputs = await conn.fetch(
            "SELECT i.id, i.kind, i.turn_id, m.content, m.extra_metadata->>'cooperation_sender_thread_id' AS sender "
            "FROM agent_inputs i JOIN messages m ON m.source_input_id=i.id WHERE i.thread_id=$1 ORDER BY i.received_seq",
            target_id,
        )
        initial = "USER_SCOPE_CHILD USER_SCOPE_WRITE" if different_project else "USER_SCOPE_CHILD"
        assert [(item["kind"], item["content"], item["sender"]) for item in inputs] == [
            ("follow_up", initial, root_id),
            ("steer", "CROSS_TREE_MESSAGE", root_id),
            ("follow_up", "USER_SCOPE_CHILD FOLLOWUP", root_id),
        ]
        assert len({item["turn_id"] for item in inputs}) == 3
        origins = await e2e_client.get(
            f"/api/agent/threads/{target_id}/input-origins", headers=e2e_headers, params=[("input_ids", item["id"]) for item in inputs]
        )
        assert origins.status_code == 200, origins.text
        origin_items = origins.json()["origins"]
        assert set(origin_items) == {item["id"] for item in inputs}
        assert all(origin["target"]["session_id"] == root_id for origin in origin_items.values())
        items = await e2e_client.get(f"/api/v1/agents/sessions/{target_id}/items", headers=e2e_headers)
        assert items.status_code == 200, items.text
        messages = items.json()["data"]
        texts = [part["text"] for item in messages if item.get("role") == "user" for part in item["content"]]
        assert texts == ["USER_SCOPE_CHILD FOLLOWUP", "CROSS_TREE_MESSAGE", initial]
        assert all("PRIVATE_ROOT_HISTORY" not in text for text in texts)
        replies = {item["turn_id"]: output_text([item]) for item in messages if item.get("phase") == "final_answer"}
        assert replies[inputs[0]["turn_id"]] == OUTPUT
        assert replies[inputs[-1]["turn_id"]] == "CROSS_TREE_FOLLOWUP_OK"
    finally:
        try:
            # 先停止派发方，避免清理查询之后继续创建独立根。
            if root_id:
                source_turn = turn_id or await conn.fetchval(
                    "SELECT id FROM agent_turns WHERE thread_id=$1 ORDER BY created_at DESC LIMIT 1", root_id
                )
                await archive_public_thread(e2e_client, e2e_headers, root_id, turn_id=source_turn)
            resources = await conn.fetch(
                "SELECT s.thread_id, s.project_id, s.uid, p.workdir_path, "
                "(SELECT id FROM agent_turns WHERE thread_id=s.thread_id ORDER BY created_at DESC LIMIT 1) AS turn_id "
                "FROM sessions s JOIN projects p ON p.id=s.project_id "
                "WHERE s.thread_id=ANY($1::text[]) OR s.created_by_run_id IN (SELECT id FROM agent_runs WHERE thread_id=$2)",
                [item for item in (root_id, target_id) if item],
                root_id,
            )
            thread_ids = {row["thread_id"] for row in resources}
            workdirs = {}
            for row in resources:
                if row["thread_id"] != root_id:
                    await archive_public_thread(e2e_client, e2e_headers, row["thread_id"], turn_id=row["turn_id"])
                if row["workdir_path"]:
                    workdirs.setdefault((row["uid"], row["workdir_path"]), set()).add(row["project_id"])
            await validate_test_runs_terminal(thread_ids)
            await delete_test_session_resources(workdirs, thread_ids, {row["project_id"] for row in resources})
            assert await conn.fetchval("SELECT count(*) FROM sessions WHERE thread_id=ANY($1::text[])", sorted(thread_ids)) == 0
            for owner_uid, path in workdirs:
                assert not (user_workspace_dir(owner_uid) / path).exists()
        finally:
            await conn.close()
            await delete_agent(e2e_client, e2e_headers, slug)
