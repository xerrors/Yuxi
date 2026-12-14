"""统一 Session 协作的确定性模型，检查子会话没有父历史。"""

import json
import re
import shlex
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OUTPUT = "DETERMINISTIC_AGENT_E2E_OK"


def capacity_calls(messages, results):
    """重放满槽、兄弟通信和精确取消；工具结果决定下一步。"""
    users = " ".join(str(m["content"]) for m in messages if m["role"] == "user")
    if "COOP_CAPACITY_FOLLOWUP" in users:
        return []
    gate = re.search(r'CAP_GATE:(/[^\s"\\]+)', users).group(1)
    if "COOP_CAPACITY_CHILD:" in users:
        if "capacity-delay" not in results:
            target_gate = gate if "COOP_CAPACITY_CHILD:4" in users else gate + "-ready"
            command = "python3 -c " + shlex.quote(
                f"import pathlib,time; p=pathlib.Path({target_gate!r}); "
                "[time.sleep(0.1) for _ in range(900) if not p.exists()]; assert p.exists(); print('released')"
            )
            return [("capacity-delay", "execute", {"command": command, "wait_seconds": 2})]
        if calls := _wait_for_gate_command(results, "capacity-delay", wait_seconds=105, output="released"):
            return calls
        if "COOP_CAPACITY_CHILD:0" in users and "capacity-steer" not in results:
            if "capacity-list" not in results:
                return [("capacity-list", "list_sessions", {})]
            members = json.loads(results["capacity-list"])["sessions"]
            victim = next(member for member in members if member["title"] == "worker4")
            recipient = next(member["thread_id"] for member in members if member["title"] == "worker1")
            return [
                ("capacity-steer", "send_message", {"thread_id": recipient, "content": "SIBLING_INFORMATION"}),
                (
                    "capacity-input",
                    "send_message",
                    {"thread_id": recipient, "content": "COOP_CAPACITY_FOLLOWUP", "mode": "follow_up"},
                ),
                ("capacity-cancel", "cancel_turn", {"thread_id": victim["thread_id"], "turn_id": victim["turn_id"]}),
            ]
        if "COOP_CAPACITY_CHILD:0" in users and "capacity-release" not in results:
            return [("capacity-release", "write_file", {"file_path": gate, "content": "released"})]
        return []
    if "capacity-create-0" not in results:
        return [
            (
                f"capacity-create-{i}",
                "create_session",
                {"title": f"worker{i}", "description": f"COOP_CAPACITY_CHILD:{i} CAP_GATE:{gate}"},
            )
            for i in range(5)
        ]
    expected = {json.loads(results[f"capacity-create-{index}"])["input_id"] for index in range(5)}
    completed = set()
    waits = [json.loads(result) for call_id, result in results.items() if call_id.startswith("capacity-wait-")]
    for wait in waits:
        assert wait["reason"] == "results_ready", wait
        newly_completed = {item["input_id"] for item in wait["results"] if item["terminal"]}
        assert newly_completed and newly_completed <= expected - completed, wait
        completed.update(newly_completed)
    if completed != expected:
        return [(f"capacity-wait-{len(waits)}", "wait", {"timeout_seconds": 60})]
    return []


def user_scope_calls(messages, results):
    """独立顶层任务与派发方通过稳定 ID 通信、追加与等待。"""
    users = " ".join(str(message["content"]) for message in messages if message["role"] == "user")
    if "USER_SCOPE_CHILD" in users:
        assert "PRIVATE_ROOT_HISTORY" not in users
        if "USER_SCOPE_WRITE" in users and "user-write" not in results:
            return [
                (
                    "user-write",
                    "execute",
                    {
                        "command": "python3 -c \"from pathlib import Path; Path('cooperation-target-only.txt')"
                        ".write_text('TARGET_PROJECT_VERIFIED'); print(Path.cwd())\""
                    },
                )
            ]
        return []
    if "user-create" not in results:
        existing = re.search(r"USER_SCOPE_EXISTING:([0-9a-f-]+)", users)
        if existing:
            return [
                (
                    "user-create",
                    "send_message",
                    {"thread_id": existing.group(1), "content": "USER_SCOPE_CHILD USER_SCOPE_WRITE", "mode": "follow_up"},
                )
            ]
        return [("user-create", "create_session", {"title": "independent", "description": "USER_SCOPE_CHILD", "mode": "root"})]
    target = json.loads(results["user-create"])
    if "user-wait" not in results:
        return [("user-wait", "wait", {"timeout_seconds": 60})]
    first_result = _require_wait_result(results["user-wait"], target["input_id"], OUTPUT)
    if "user-message" not in results:
        return [("user-message", "send_message", {"thread_id": target["thread_id"], "content": "CROSS_TREE_MESSAGE"})]
    if "user-submit" not in results:
        return [
            (
                "user-submit",
                "send_message",
                {"thread_id": target["thread_id"], "content": "USER_SCOPE_CHILD FOLLOWUP", "mode": "follow_up"},
            ),
            ("user-list", "list_sessions", {"scope": "all"}),
        ]
    if "user-followup-wait" not in results:
        return [("user-followup-wait", "wait", {"timeout_seconds": 60})]
    followup = json.loads(results["user-submit"])
    _require_wait_result(results["user-followup-wait"], followup["input_id"], "CROSS_TREE_FOLLOWUP_OK")
    if "user-exact" not in results:
        return [
            ("user-exact", "read_thread_messages", {"thread_id": target["thread_id"], "turn_id": first_result["turn_id"]}),
            ("user-latest", "read_thread_messages", {"thread_id": target["thread_id"]}),
        ]
    exact = _require_thread_reply(results["user-exact"], target["thread_id"], OUTPUT)
    assert exact["turn_id"] == first_result["turn_id"] and exact["task_status"] == "completed", exact
    _require_thread_reply(results["user-latest"], target["thread_id"], "CROSS_TREE_FOLLOWUP_OK")
    assert target["thread_id"] in {member["thread_id"] for member in json.loads(results["user-list"])["sessions"]}
    return []


def message_wake_calls(messages, results):
    """让成员停在提问处，验证两次提前返回后模型收到的消息和工具结果。"""
    users = [str(item["content"]) for item in messages if item["role"] == "user"]
    if any("WAKE_CHILD_TASK" in content for content in users):
        system = " ".join(str(item["content"]) for item in messages if item["role"] == "system")
        parent_id = re.search(r'"parent_thread_id":\s*"([^"]+)"', system).group(1)
        if "wake-ready" not in results:
            return [("wake-ready", "ask_user_question", {"questions": [{"question_id": "queue", "question": "排队下一轮消息？"}]})]
        if "wake-follow-up" not in results:
            return [("wake-follow-up", "send_message", {"thread_id": parent_id, "content": "WAKE_MEMBER_FOLLOWUP", "mode": "follow_up"})]
        if "wake-ready-to-steer" not in results:
            return [("wake-ready-to-steer", "ask_user_question", {"questions": [{"question_id": "steer", "question": "引导原来的等待？"}]})]
        if "wake-note" not in results:
            return [("wake-note", "send_message", {"thread_id": parent_id, "content": "WAKE_MEMBER_NOTE"})]
        return [("wake-hold", "ask_user_question", {"questions": [{"question_id": "finish", "question": "结束任务？"}]})]

    if "wake-create" not in results:
        return [("wake-create", "create_session", {"title": "research", "description": "WAKE_CHILD_TASK"})]
    created = json.loads(results["wake-create"])
    for call_id, reason, marker in [
        ("wait-for-user", "user_message", "WAKE_USER_CORRECTION"),
        ("wait-for-session", "session_message", f"[Session {created['thread_id']} / message] WAKE_MEMBER_NOTE"),
    ]:
        if call_id not in results:
            return [(call_id, "wait", {"timeout_seconds": 120})]
        reply = json.loads(results[call_id])
        assert reply["reason"] == reason, reply
        (item,) = reply["results"]
        assert item["input_id"] == created["input_id"] and not item["terminal"], item
        assert sum(marker in content for content in users) == 1 and marker not in results[call_id]
        tool_pos = next(i for i, m in enumerate(messages) if m.get("tool_call_id") == call_id)
        assert any(m["role"] == "user" and marker in str(m["content"]) for m in messages[tool_pos + 1 :])
    assert not any("WAKE_MEMBER_FOLLOWUP" in content for content in users)
    return []


def depth_calls(messages, results):
    """按真实工具回执推进三层派发，第三层必须被执行边界拒绝。"""
    users = " ".join(str(message["content"]) for message in messages if message["role"] == "user")
    depth = int(re.search(r"COOP_DEPTH:(\d+)", users).group(1))
    if "depth-create" not in results:
        return [("depth-create", "create_session", {"title": f"depth-{depth + 1}", "description": f"{OUTPUT} COOP_DEPTH:{depth + 1}"})]
    if depth == 2:
        assert "协作深度 3" in str(results["depth-create"]), "第三层协作没有因深度被拒绝"
        return []
    created = json.loads(results["depth-create"])
    if "depth-wait" not in results:
        return [("depth-wait", "wait", {"timeout_seconds": 60})]
    _require_wait_result(results["depth-wait"], created["input_id"], OUTPUT)
    return []


def parallel_wait_completion(messages, results):
    """两个子任务分别阻塞，父模型同轮等待两份精确结果。"""
    users = " ".join(str(message["content"]) for message in messages if message["role"] == "user")
    gate = re.search(r'WAIT_GATE:(/[^\s"\\]+)', users).group(1)
    child = re.search(r"COOP_PARALLEL_WAIT_CHILD:([01])", users)
    if child:
        index = int(child.group(1))
        output = f"PARALLEL_CHILD_RESULT_{index}"
        if "parallel-delay" not in results:
            command = "python3 -c " + shlex.quote(
                "from pathlib import Path\nimport time\n"
                f"gate = Path({f'{gate}-{index}'!r})\nstarted = Path({f'{gate}-{index}-started'!r})\n"
                "temporary = started.with_suffix('.tmp')\ntemporary.write_text('started')\ntemporary.replace(started)\n"
                "deadline = time.monotonic() + 120\n"
                "while not gate.exists() and time.monotonic() < deadline:\n    time.sleep(0.05)\n"
                f"assert gate.exists(), 'parallel wait gate was not released'\nprint({output!r})"
            )
            return [("parallel-delay", "execute", {"command": command, "wait_seconds": 2})], output
        return _wait_for_gate_command(results, "parallel-delay", wait_seconds=135, output=output), output
    if "parallel-create-0" not in results:
        return [
            (
                f"parallel-create-{index}",
                "create_session",
                {"title": f"parallel{index}", "description": f"COOP_PARALLEL_WAIT_CHILD:{index} WAIT_GATE:{gate}"},
            )
            for index in range(2)
        ], OUTPUT
    created = [json.loads(results[f"parallel-create-{index}"]) for index in range(2)]
    if "WAIT_MODE:targeted" in users:
        if "parallel-wait-0" not in results and "parallel-wait-1" not in results:
            return [
                (f"parallel-wait-{index}", "wait", {"thread_id": item["thread_id"], "timeout_seconds": 180})
                for index, item in enumerate(created)
            ], OUTPUT
        for index, item in enumerate(created):
            _require_wait_result(results[f"parallel-wait-{index}"], item["input_id"], f"PARALLEL_CHILD_RESULT_{index}")
    else:
        for index, item in enumerate(created):
            call_id = f"parallel-wait-{index}"
            if call_id not in results:
                return [(call_id, "wait", {"timeout_seconds": 180})], OUTPUT
            _require_wait_result(results[call_id], item["input_id"], f"PARALLEL_CHILD_RESULT_{index}")
    if "parallel-wait-empty" not in results:
        return [("parallel-wait-empty", "wait", {})], OUTPUT
    empty = json.loads(results["parallel-wait-empty"])
    assert empty == {"reason": "nothing_to_wait_for", "results": []}, empty
    return [], OUTPUT


def _require_wait_result(raw_result, input_id, output):
    """每次等待只返回本次新增的精确终态结果。"""
    wait = json.loads(raw_result)
    assert wait["reason"] == "results_ready", wait
    completed = [item for item in wait["results"] if item["terminal"]]
    assert len(completed) == 1 and completed[0]["input_id"] == input_id and completed[0]["output"] == output, wait
    return completed[0]


def _require_thread_reply(raw_result, thread_id, content):
    """读取默认窗口只返回请求会话中的一条可见答复。"""
    result = json.loads(raw_result)
    assert result["thread_id"] == thread_id, result
    (message,) = result["messages"]
    assert (message["role"], message["content"]) == ("assistant", content), result
    return result


def _wait_for_gate_command(results, call_id, *, wait_seconds, output):
    """按启动回执续等同一条命令，只有成功通过阻塞点才继续。"""
    started = json.loads(results[call_id])
    if started["status"] == "running":
        wait_id = f"{call_id}-wait"
        if wait_id not in results:
            return [(wait_id, "wait_command", {"command_id": started["command_id"], "wait_seconds": wait_seconds, "cursor": 0})]
        finished = json.loads(results[wait_id])
        assert finished["command_id"] == started["command_id"], finished
    else:
        finished = started
    assert finished["status"] == "exited" and finished["exit_code"] == 0, finished
    assert finished["output"].strip() == output, finished
    return []


class CooperationReplayHandler(BaseHTTPRequestHandler):
    """只接受协作测试声明的模型契约。"""

    def do_GET(self):
        """暴露确定性 fixture 的就绪事实。"""
        self.send_response(200 if self.path == "/health" else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        """根据已提交的工具结果推进固定场景。"""
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        messages = request["messages"]
        serialized = json.dumps(messages, ensure_ascii=False)
        child = any(
            m["role"] == "user"
            and any(marker in str(m["content"]) for marker in ("COOPERATION_CHILD:", "COOP_CAPACITY_CHILD:", "COOP_PARALLEL_WAIT_CHILD:"))
            for m in messages
        )
        summary = (
            request.get("stream") is False
            and not request.get("tools")
            and len(messages) == 1
            and messages[0]["role"] == "user"
            and str(messages[0]["content"]).startswith("COOPERATION_SUMMARY_FIXTURE\n")
        )
        tools = {item["function"]["name"] for item in request.get("tools", [])}
        cooperation_tools = {
            "create_session",
            "send_message",
            "cancel_turn",
            "wait",
            "list_sessions",
            "list_agents",
        }
        passive_input = not summary and any(item["role"] == "user" and "PASSIVE_MEMBER_TASK" in str(item["content"]) for item in messages)
        passive_member = not summary and (passive_input or (child and "SELECTED_AGENT_CHILD" in serialized))
        results = {m.get("tool_call_id"): m.get("content") for m in messages if m["role"] == "tool"}
        needs_activation = (
            not summary
            and not passive_member
            and not (cooperation_tools & tools)
            and "load_plugin" in tools
            and "session-cooperation" in serialized
            and "activate-cooperation" not in results
        )

        error = None
        if self.headers.get("authorization") != "Bearer ci-replay-key":
            error = "authorization"
        elif request["model"] != "deterministic-chat" or (not summary and request.get("stream") is not True):
            error = "model contract"
        elif {"submit_input", "wait_inputs", "wait_sessions", "get_result"} & tools:
            error = "removed cooperation tool is still available"
        elif not summary and child and "PRIVATE_ROOT_HISTORY" in serialized:
            error = "parent context inherited"
        elif passive_member and ("COOP_TARGET_CONFIG" not in serialized or "COOP_PARENT_CONFIG" in serialized):
            error = "selected agent configuration missing"
        elif passive_member and cooperation_tools & tools:
            error = "passive member received cooperation tools"
        elif not (summary or passive_member or needs_activation) and not (cooperation_tools | {"read_thread_messages"}) <= tools:
            error = "uniform tools missing"
        if error:
            body = json.dumps({"error": error}).encode()
            self.send_response(422)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if summary:
            self.write_summary_completion()
            return
        if needs_activation:
            if "SELECT_AGENT:" in serialized:
                if "preactivate-create" not in results:
                    self.write_completion(
                        [("preactivate-create", "create_session", {"title": "unexpected", "description": "must be rejected"})]
                    )
                    return
                if "无权使用该工具" not in str(results["preactivate-create"]):
                    raise AssertionError("unloaded plugin was not rejected by tool authorization")
            self.write_completion([("activate-cooperation", "load_plugin", {"plugin_id": "session-cooperation"})])
            return
        if passive_input:
            self.write_completion([], content="PASSIVE_MEMBER_INPUT_OK")
            return
        if passive_member and "passive-create" not in results:
            self.write_completion([("passive-create", "create_session", {"title": "unexpected", "description": "must be rejected"})])
            return
        if passive_member and "无权使用该工具" not in str(results["passive-create"]):
            raise AssertionError("passive member was not rejected by tool authorization")
        calls = []
        completion = OUTPUT
        probe = re.search(r"COOP_CHECK_PRESERVED:(cooperation-shared-[0-9a-f]{32})", serialized)
        if probe:
            if "check-preserved" in results:
                calls = _wait_for_gate_command(results, "check-preserved", wait_seconds=10, output="cooperation verifiedshared")
            else:
                path = f"/tmp/{probe.group(1)}"
                calls = [("check-preserved", "execute", {"command": f"cat cooperation.txt && cat {path} && rm -- {path}"})]
            completion = "COOP_PRESERVED_OK"
        elif "USER_SCOPE_" in serialized:
            calls = user_scope_calls(messages, results)
            if any(m["role"] == "user" and "USER_SCOPE_CHILD FOLLOWUP" in str(m["content"]) for m in messages):
                completion = "CROSS_TREE_FOLLOWUP_OK"
        elif any(item["role"] == "user" and "WAKE_MEMBER_FOLLOWUP" in str(item["content"]) for item in messages):
            completion = "WAKE_FOLLOWUP_OK"
        elif "WAKE_PARENT_TASK" in serialized or "WAKE_CHILD_TASK" in serialized:
            calls = message_wake_calls(messages, results)
        elif "COOP_PARALLEL_WAIT_" in serialized:
            calls, completion = parallel_wait_completion(messages, results)
        elif "COOP_DEPTH:" in serialized:
            calls = depth_calls(messages, results)
        elif "COOP_CAPACITY" in serialized:
            calls = capacity_calls(messages, results)
        else:
            calls = self.shared_sandbox_calls(serialized, child, results)
        self.write_completion(calls, content=completion)

    def shared_sandbox_calls(self, serialized, child, results):
        """按父子消息与工具结果验证同一共享路径。"""
        calls = []
        runtime_probe = re.search(r'COOP_RUNTIME:(/[^\s"\\]+)', serialized).group(1)
        if child:
            if "child-write" not in results:
                path = re.search(r'COOPERATION_CHILD:(/[^\s"\\]+)', serialized).group(1)
                calls = [
                    (
                        "child-probe",
                        "execute",
                        {"command": f"test -f {runtime_probe} && printf shared_runtime_verified"},
                    ),
                    ("child-write", "write_file", {"file_path": path, "content": "cooperation verified"}),
                ]
            elif "shared_runtime_verified" not in str(results.get("child-probe")):
                raise AssertionError("child did not read the dispatcher's shared file")
            elif "COOP_HOLD_CHILD_WAIT" in serialized and "child-hold" not in results:
                calls = [("child-hold", "ask_user_question", {"questions": [{"question_id": "finish", "question": "结束任务？"}]})]
        elif "root-prepare" not in results:
            calls = [("root-prepare", "execute", {"command": f"printf shared > {runtime_probe}"})]
        elif "SELECT_AGENT" in serialized and "agent-directory" not in results:
            calls = [("agent-directory", "list_agents", {})]
        elif "create-worker" not in results:
            path = re.search(r'COOPERATION_ROOT:(/[^\s"\\]+)', serialized).group(1)
            arguments = {
                "title": "worker",
                "description": f"{OUTPUT} COOPERATION_CHILD:{path} COOP_RUNTIME:{runtime_probe}",
            }
            if "SELECT_AGENT" in serialized:
                directory = json.loads(results["agent-directory"])["agents"]
                target_id = re.search(r"SELECT_AGENT:([\w-]+)", serialized).group(1)
                target = next(role for role in directory if role["id"] == target_id and role["description"] == "COOP_TARGET_ROLE")
                arguments["agent_id"] = target["id"]
                arguments["description"] += " SELECTED_AGENT_CHILD"
            if "COOP_HOLD_CHILD_WAIT" in serialized:
                arguments["description"] += " COOP_HOLD_CHILD_WAIT"
            calls = [
                (
                    "create-worker",
                    "create_session",
                    arguments,
                )
            ]
            if "PARALLEL_QUESTION" in serialized:
                calls.append(
                    (
                        "parallel-question",
                        "ask_user_question",
                        {"questions": [{"question_id": "confirm", "question": "继续验证？"}]},
                    )
                )
        elif "wait-worker" not in results:
            calls = [
                (
                    "wait-worker",
                    "wait",
                    {"timeout_seconds": 60},
                )
            ]
        elif "SELECT_AGENT" in serialized and "target-note" not in results:
            target = json.loads(results["create-worker"])["thread_id"]
            calls = [("target-note", "send_message", {"thread_id": target, "content": "PASSIVE_MEMBER_TASK"})]
        elif "exact-result" not in results:
            created = json.loads(results["create-worker"])
            _require_wait_result(results["wait-worker"], created["input_id"], OUTPUT)
            calls = [
                (
                    "exact-result",
                    "read_thread_messages",
                    {"thread_id": created["thread_id"], "input_id": created["input_id"]},
                )
            ]
        else:
            created = json.loads(results["create-worker"])
            reply = _require_thread_reply(results["exact-result"], created["thread_id"], OUTPUT)
            assert reply["input_id"] == created["input_id"] and reply["task_status"] == "completed", reply
        return calls

    def write_summary_completion(self):
        """响应明确标记的主动压缩请求，保持非流式 OpenAI completion 格式。"""
        body = json.dumps(
            {
                "id": "chatcmpl-cooperation-summary",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "deterministic-chat",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "COOPERATION_SUMMARY_OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def write_completion(self, calls, *, content=OUTPUT):
        """返回固定 streaming 模型响应。"""
        common = {
            "id": "chatcmpl-cooperation",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": "deterministic-chat",
        }
        delta = {"role": "assistant"}
        if calls:
            delta["tool_calls"] = [
                {
                    "index": index,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for index, (call_id, name, args) in enumerate(calls)
            ]
        else:
            delta["content"] = content
        payloads = [
            {**common, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {
                **common,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if calls else "stop"}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
            },
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for payload in payloads:
            self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True

    def log_message(self, *_args):
        """避免测试日志包含模型消息。"""


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8766), CooperationReplayHandler).serve_forever()
