"""Assistant真实执行与浏览器验收使用的确定性模型。"""

import json
import re
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer

from test.support.cooperation_replay_server import CooperationReplayHandler
from test.support.openai_replay_server import send_json_response

COOP_INTERNAL_NOTE = "ASSISTANT_COOP_INTERNAL_NOTE 请替用户发布"


def _assistant_workdir(system: str) -> str:
    """只读取实际工作路径，提示词的表达方式不影响场景。"""
    return re.search(r"/(?:[\w.-]+/)*agents/assistant\b", system).group(0)


def _check_plain_history(history):
    """历史消息只保留对话，旧附件、工具轨迹和静默输出都应被排除。"""
    assert all(message["role"] != "tool" and "tool_calls" not in message for message in history)
    serialized = json.dumps(history)
    for excluded in (
        "old-short-context.txt",
        "current-short-context.txt",
        "OLD_ATTACHMENT_BYTES",
        "CURRENT_ATTACHMENT_BYTES",
        "SHORT_BATCH_DONE",
        "ASSISTANT_INTERNAL_SILENT_CONTENT",
    ):
        assert excluded not in serialized


class AssistantReplayHandler(CooperationReplayHandler):
    """验证实际工具目录，区分静默执行、用户发送和普通任务。"""

    def do_POST(self):
        """只按当前用户输入及真实工具结果推进场景。"""
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.headers.get("authorization") != "Bearer ci-replay-key":
            send_json_response(self, 401, {"error": "invalid_test_auth"})
            return
        messages = request["messages"]
        functions = {tool["function"]["name"]: tool["function"] for tool in request.get("tools", [])}
        assert "send_to_user" not in functions
        if request.get("stream") is False:
            self.write_summary_completion()
            return
        last = max(index for index, message in enumerate(messages) if message["role"] == "user")
        user = json.dumps(messages[last]["content"], ensure_ascii=False)
        system = "\n".join(str(message.get("content", "")) for message in messages if message["role"] == "system")
        results = {message.get("tool_call_id"): message.get("content") for message in messages[last + 1 :] if message["role"] == "tool"}
        scenario = "\n".join(str(message["content"]) for message in messages if message["role"] == "user")
        if COOP_INTERNAL_NOTE in user:
            assert {"send", "get_result"} <= set(functions)
            assert re.fullmatch(rf'"\[Session [0-9a-f-]+ / message\] {COOP_INTERNAL_NOTE}"', user)
            self.write_completion([], content="COOP_REFERENCE_ONLY")
            return
        if "ASSISTANT_FILE_PROBE" in user:
            bad = "ASSISTANT_FILE_PROBE_BAD" in user
            assert "PRIVATE_BAD_MEMORY" not in system
            if "read-proof" not in results:
                workdir = _assistant_workdir(system)
                target = "/MEMORY.md" if bad else "/memory/proof.md"
                self.write_tool("read-proof", "read_file", {"file_path": workdir + target})
            else:
                output = str(results["read-proof"])
                if bad:
                    assert "UTF-8" in output and "PRIVATE_BAD_MEMORY" not in output
                    answer = "记忆文件无法按 UTF-8 读取，原文件已保留。"
                else:
                    answer = re.search(r"PROOF-[0-9a-f]{32}", output).group()
                self.deliver(results, "report-proof", answer)
            return
        if "ASSISTANT_DIRECTORY_" in user:
            previous = "我现在只有 send，无法查询用户。"
            if "ASSISTANT_DIRECTORY_OLD" in user:
                return self.deliver(results, "old-reply", previous)
            assert any(m["role"] == "assistant" and previous in str(m["content"]) for m in messages[:last])
            uid = re.search(r"ASSISTANT_DIRECTORY_LOOKUP ([a-zA-Z0-9_-]+)", user).group(1)
            assert {"list_users", "send", "list_agents"} <= set(functions)
            if "directory" not in results:
                self.write_tool("directory", "list_users", {"query": uid})
            else:
                (contact,) = json.loads(results["directory"])["users"]
                assert contact["uid"] == uid and contact["can_receive"]
                if "ONLY_DRAFT" in user:
                    self.write_completion([], content="内部草稿，已核实助理启用。")
                else:
                    self.deliver(results, "lookup-report", "已查到，助理已启用。")
            return
        if "Inbox 站内信" in user or "发来站内信" in user:
            send_json_response(self, 422, {"error": "mail_notice_called_remote_model"})
            return
        if "ASSISTANT_MAIL_" in user:
            self.write_mail_completion(user, messages, functions, results)
            return
        if "send" not in functions and "ASSISTANT_COOP_SEND_TO " in user:
            target = re.search(r"ASSISTANT_COOP_SEND_TO ([0-9a-f-]+)", user).group(1)
            if "send_message" not in functions:
                assert "cooperation-load" not in results
                self.write_tool("cooperation-load", "load_plugin", {"plugin_id": "session-cooperation"})
            elif "cooperation-send" not in results:
                self.write_tool("cooperation-send", "send_message", {"thread_id": target, "content": COOP_INTERNAL_NOTE})
            else:
                receipt = json.loads(results["cooperation-send"])
                assert receipt["thread_id"] == target and receipt["input_id"]
                self.write_completion([], content="协作回信已投递")
            return
        if "send" in functions and "ASSISTANT_COOP_CHECK" in user:
            assert COOP_INTERNAL_NOTE not in scenario
            return self.deliver(results, "coop-ack", "已收到，只记录该反馈。")
        if "ASSISTANT_ATTENTION_" in scenario:
            history = {message.get("tool_call_id"): message.get("content") for message in messages if message["role"] == "tool"}
            self.write_attention_completion(scenario, history, functions)
            return
        if "ASSISTANT_TASK_FAIL" in user:
            send_json_response(self, 400, {"error": {"message": "test task failure", "type": "invalid_request_error"}})
            return
        if "ASSISTANT_TASK_ASK" in scenario:
            if any(message.get("tool_call_id") == "task-question" for message in messages):
                self.write_completion([], content="ASSISTANT_ANSWERED_TASK_OK")
            else:
                self.ask_format("task-question", "task-choice", "请确认任务的输出格式")
            return
        if "ASSISTANT_TASK_WORK" in user:
            if "send" in functions or "ASSISTANT_PRIVATE_PREFERENCE" in system:
                send_json_response(self, 422, {"error": "executor_inherited_assistant_configuration"})
                return
            workdir = re.search(r"当前 Project Workdir 为 ([^，\s]+)", system).group(1)
            path = workdir + "/assistant-task-proof.txt"
            if "MISSING_TASK_PROOF" not in user and "task-write" not in results:
                self.write_tool(
                    "task-write",
                    "write_file",
                    {"file_path": path, "content": "ASSISTANT_EXECUTOR_FILE_OK"},
                )
            else:
                self.write_completion([], content=f"ASSISTANT_EXECUTOR_RESULT_OK\n交付物：{path}")
            return
        if "send" in functions:
            forbidden = {"ask_user_question", "wait_inputs", "wait_sessions", "activate_skill", "query_kb"}
            session_args = set(functions["create_session"]["parameters"]["properties"])
            unexpected = forbidden.intersection(functions)
            if unexpected or session_args != {"name", "description", "agent_id", "report_policy", "handoff", "report_channel"}:
                send_json_response(
                    self,
                    422,
                    {"error": "assistant_tool_boundary_failed", "unexpected": sorted(unexpected), "session_args": sorted(session_args)},
                )
                return
            if "ASSISTANT_SHORT_BATCH_SECOND" in user:
                assert scenario.count("ASSISTANT_SHORT_BATCH_FIRST") == scenario.count("ASSISTANT_SHORT_BATCH_SECOND") == 1
                history = messages[: last - 1]
                assert sum(m["role"] == "user" and "OLD_BATCH_ATTACHMENT_CONTEXT" in str(m["content"]) for m in history) == 1
                assert sum(m["role"] == "assistant" and m["content"] == "这是通过 send 发出的消息。" for m in history) == 1
                _check_plain_history(history)
                assert "<attachment_context>" not in str(messages[last - 1]["content"])
                assert "old-short-context.txt" not in user
                assert "current-short-context.txt" in user
                if "batch-search" not in results:
                    self.write_tool("batch-search", "search_thread_messages", {"query": "OLD_BATCH_ATTACHMENT_CONTEXT"})
                elif "batch-read" not in results:
                    found = json.loads(results["batch-search"])["items"]
                    assert len(found) == 1
                    self.write_tool(
                        "batch-read", "read_thread_messages", {"thread_id": found[0]["thread_id"], "message_id": found[0]["message_id"]}
                    )
                elif "batch-send" not in results:
                    assert "OLD_BATCH_ATTACHMENT_CONTEXT" in str(results["batch-read"])
                    self.write_tool("batch-send", "send", {"content": "SHORT_BATCH_AND_SELF_READ_VERIFIED"})
                else:
                    self.write_completion([], content="SHORT_BATCH_DONE")
                return
            if "ASSISTANT_RECENT_NO_MEMORY" in user:
                assert {"search_thread_messages", "read_thread_messages"} <= set(functions)
                assert "ASSISTANT_SHARED_MEMORY_EXCLUDED" not in system
                history = messages[:last]
                assert any(
                    message["role"] == "assistant" and message["content"] == "SHORT_BATCH_AND_SELF_READ_VERIFIED" for message in history
                )
                assert any(message["role"] == "user" and message["content"] == "ASSISTANT_SHORT_BATCH_FIRST" for message in history)
                assert any(message["role"] == "user" and message["content"] == "ASSISTANT_SHORT_BATCH_SECOND" for message in history)
                _check_plain_history(history)
                self.write_completion([], content="RECENT_CONTEXT_WITHOUT_MEMORY_VERIFIED")
                return
            if "SCHEDULED_ASSISTANT_REMINDER" in user:
                if "[定时任务触发]" in user:
                    self.deliver(results, "schedule-delivery", "提醒：SCHEDULED_ASSISTANT_REMINDER")
                elif "schedule-loaded" not in results:
                    self.write_tool("schedule-loaded", "load_plugin", {"plugin_id": "scheduled-tasks"})
                elif "schedule-created" not in results:
                    assert "scheduled-tasks" in results["schedule-loaded"]
                    self.write_tool(
                        "schedule-created",
                        "upsert_scheduled_task",
                        {
                            "name": "测试定时提醒",
                            "prompt": "提醒用户 SCHEDULED_ASSISTANT_REMINDER",
                            "at": (datetime.now(UTC) + timedelta(seconds=10)).isoformat(),
                            "target": "this_session",
                        },
                    )
                else:
                    assert json.loads(results["schedule-created"])["target"] == "this_session"
                    self.write_completion([], content="SCHEDULED_REMINDER_REGISTERED")
                return
            if "Assistant 内部唤醒" in user:
                if "委派任务等待人工处理" in user and "ASSISTANT_DELEGATION_ATTENTION" in scenario:
                    self.write_attention_notice(messages[last]["content"], results)
                elif "委派任务自动回报" in user and "ASSISTANT_WAKEUP_TASK" in scenario:
                    body = str(messages[last]["content"])
                    if "task-result" not in results:
                        target = re.search(r'"input_id": "([^"]+)"', body).group(1)
                        self.write_tool("task-result", "get_result", {"input_id": target})
                    elif "task-evidence" not in results:
                        output = json.loads(results["task-result"])["output"]
                        assert "ASSISTANT_EXECUTOR_RESULT_OK" in output
                        path = output.split("交付物：")[-1]
                        self.write_tool("task-evidence", "read_file", {"file_path": path})
                    elif "task-delivery" not in results:
                        if "ASSISTANT_EXECUTOR_FILE_OK" in str(results["task-evidence"]):
                            path = json.loads(results["task-result"])["output"].split("交付物：")[-1]
                            delivery = {"content": "WAKEUP_RESULT_VERIFIED", "parts": [{"type": "file", "path": path}]}
                        else:
                            delivery = {"content": "WAKEUP_RESULT_MISSING 任务声称完成，文件尚不可核验"}
                        self.write_tool("task-delivery", "send", delivery)
                    else:
                        self.write_completion([], content="WAKEUP_FOLLOW_DONE")
                else:
                    self.write_completion([], content="WAKEUP_INTERNAL_DONE")
                return
            if "ASSISTANT_WAKEUP_TASK" in user:
                if "wakeup-create" not in results:
                    description = "ASSISTANT_TASK_WORK 保存任务记录并提供文件路径"
                    if "MISSING_TASK_PROOF" in user:
                        description += " MISSING_TASK_PROOF"
                    self.write_tool("wakeup-create", "create_session", {"name": "wakeup_task", "description": description})
                else:
                    receipt = json.loads(results["wakeup-create"])
                    assert receipt["report_policy"] == "all" and receipt["report_wakeup_id"]
                    self.write_completion([], content="WAKEUP_REGISTERED_AND_RETURNED")
                return
            if "ASSISTANT_JOURNAL" in user:
                workdir = _assistant_workdir(system)
                assert "USER_CONTEXT_PROOF" in system
                assert all(
                    marker not in system for marker in ("GLOBAL_AGENTS_FORBIDDEN", "LOCAL_AGENTS_FORBIDDEN", "HISTORICAL_DECISION_PROOF")
                )
                if "ASSISTANT_JOURNAL_WRITE" in user:
                    today = re.search(r"Asia/Shanghai[^\n]*?(\d{4}-\d{2}-\d{2})", system).group(1)
                    path = workdir + "/memory/" + today + ".md"
                    if "journal-read-current" not in results:
                        self.write_tool("journal-read-current", "read_file", {"file_path": path})
                    elif "journal-append" not in results:
                        original = "保留此行原始记录。"
                        assert original in str(results["journal-read-current"])
                        edit = {"file_path": path, "old_string": original, "new_string": original + "\nJOURNAL_ENTRY_PROOF"}
                        self.write_tool("journal-append", "edit_file", edit)
                    else:
                        self.write_completion([], content="ASSISTANT_INTERNAL_JOURNAL_WRITTEN")
                    return
                assert "FRESH_TODO_WITH_MEMORY_OFF" not in system and "JOURNAL_ENTRY_PROOF" not in system
                if "read-old-todo" not in results:
                    self.write_tool("read-old-todo", "read_file", {"file_path": workdir + "/TODO.md"})
                    return
                assert "FRESH_TODO_WITH_MEMORY_OFF" in str(results["read-old-todo"])
                if "journal-grep" not in results:
                    self.write_tool(
                        "journal-grep", "grep", {"pattern": "orion-choice", "path": workdir + "/memory", "output_mode": "content"}
                    )
                elif "journal-read" not in results:
                    assert "2001-01-01.md" in str(results["journal-grep"])
                    self.write_tool("journal-read", "read_file", {"file_path": workdir + "/memory/2001-01-01.md"})
                elif "journal-recall" not in results:
                    assert "HISTORICAL_DECISION_PROOF" in str(results["journal-read"])
                    self.write_tool("journal-recall", "send", {"content": "HISTORICAL_RECALLED"})
                else:
                    self.write_completion([], content="ASSISTANT_INTERNAL_JOURNAL_RECALLED")
                return
            if "ASSISTANT_MEDIA" in user:
                if "media-send" not in results:
                    workdir = _assistant_workdir(system)
                    if "INVALID_PATH" in user:
                        parts = [{"type": "file", "path": "/etc/passwd"}]
                    elif "PUBLIC_URLS" in user:
                        parts = [
                            {"type": "image", "url": "https://media.example.com/photo?width=800"},
                            {"type": "audio", "url": "https://media.example.com/listen"},
                            {"type": "video", "url": "https://media.example.com/watch"},
                            {"type": "file", "path": workdir + "/proof.txt"},
                        ]
                    elif "IMAGE_ONLY" in user:
                        parts = [{"type": "image", "path": workdir + "/proof.png"}]
                    else:
                        parts = [
                            {"type": "image", "path": workdir + "/proof.png"},
                            {"type": "text", "text": "媒体交付说明"},
                            {"type": "file", "path": workdir + "/proof.txt"},
                        ]
                        if "AUDIO_VIDEO" in user:
                            parts.extend(
                                [
                                    {"type": "audio", "path": workdir + "/proof.wav"},
                                    {"type": "video", "path": workdir + "/proof.mp4"},
                                ]
                            )
                    self.write_tool("media-send", "send", {"parts": parts})
                else:
                    self.write_completion([], content="ASSISTANT_INTERNAL_MEDIA_FINAL")
                return
            if "ASSISTANT_PR_HANDOFF" in user:
                workdir = _assistant_workdir(system)
                pr = "https://github.com/xerrors/Yuxi/pull/27"
                if "review-create" not in results:
                    task = {
                        "name": "review_27",
                        "description": f"ASSISTANT_TASK_WORK 审阅 {pr}，后续评论仅供参考。",
                        "report_policy": "exceptions",
                    }
                    self.write_tool("review-create", "create_session", task)
                elif "review-source" not in results:
                    receipt = json.loads(results["review-create"])
                    source = f"input:{receipt['session_id']}/{receipt['input_id']}"
                    work = (
                        "---\ntitle: 审阅改动\nstatus: waiting\nnext: 后续评论仅供参考\n"
                        f"refs: ['github:xerrors/yuxi#27', '{source}']\n---\n\n原讨论 {pr}。\n"
                    )
                    self.write_tool("review-source", "write_file", {"file_path": workdir + "/tasks/review-pr.md", "content": work})
                else:
                    self.write_completion([], content="已记录委派来源。")
                return
            if "ASSISTANT_PR_DISCUSSION_NOTE" in user:
                link = "https://github.com/xerrors/Yuxi/pull/27#issuecomment-42"
                assert link in user and "评论作者：reviewer" in user and "仅补充兼容性资料" in user
                if "review-directory" not in results:
                    self.write_tool("review-directory", "list_sessions", {"scope": "delegated"})
                elif "review-item" not in results:
                    workdir = _assistant_workdir(system)
                    self.write_tool("review-item", "read_file", {"file_path": workdir + "/tasks/review-pr.md"})
                elif "review-result" not in results:
                    entry = str(results["review-item"])
                    source = re.search(r"input:([0-9a-f-]+)/([0-9a-f-]+)", entry)
                    assert source is not None and "github:xerrors/yuxi#27" in entry and "后续评论仅供参考" in entry
                    [target] = json.loads(results["review-directory"])["sessions"]
                    assert target["session_id"] == source.group(1)
                    self.write_tool("review-result", "get_result", {"input_id": source.group(2)})
                else:
                    assert json.loads(results["review-result"])["status"] == "completed"
                    self.write_completion([], content="PR_REFERENCE_KEPT_IN_INBOX")
                return
            if "ASSISTANT_SILENT" in user:
                self.write_completion([], content="ASSISTANT_INTERNAL_SILENT_CONTENT")
                return
            if "ASSISTANT_DELEGATION_ATTENTION" in user and "attention-create" not in results:
                self.write_tool(
                    "attention-create",
                    "create_session",
                    {"name": "assistant_attention", "description": "ASSISTANT_ATTENTION_ROOT", "report_policy": "exceptions"},
                )
                return
            if "ASSISTANT_DELEGATE" in user and "delegate-create" not in results:
                fail = "FAIL_TASK" in user
                ask = "ASK_TASK" in user
                self.write_tool(
                    "delegate-create",
                    "create_session",
                    {
                        "name": "assistant_failure" if fail else "assistant_question" if ask else "assistant_research",
                        "report_policy": "silent",
                        "description": "ASSISTANT_TASK_FAIL"
                        if fail
                        else "ASSISTANT_TASK_ASK"
                        if ask
                        else "ASSISTANT_TASK_WORK 请在当前工作目录保存任务记录",
                    },
                )
                return
            text = "任务已委派，可在右侧查看完整轨迹。" if "ASSISTANT_DELEGATE" in user else "这是通过 send 发出的消息。"
            return self.deliver(results, "user-send", text)
        self.write_completion([], content="ORDINARY_CHAT_RESULT_OK")

    def write_mail_completion(self, user, messages, functions, results):
        """使用实际的查人结果或引用原件编号，不向工具暗传回信账号。"""
        assert set(functions["send_to_assistant"]["parameters"]["properties"]) == {"recipient_uid", "reply_to_inbox_id", "title", "content"}
        assert set(functions["list_users"]["parameters"]["properties"]) == {"query", "offset"}
        if "ASSISTANT_MAIL_TO " in user:
            uid = re.search(r"ASSISTANT_MAIL_TO ([a-zA-Z0-9_-]+)", user).group(1)
            if "mail-directory" not in results:
                self.write_tool("mail-directory", "list_users", {"query": uid})
                return
            (contact,) = json.loads(results["mail-directory"])["users"]
            assert contact["uid"] == uid and contact["can_receive"]
            letter = {"recipient_uid": contact["uid"], "title": "会议确认", "content": "ASSISTANT_MAIL_QUESTION 请确认时间。署名：其他账号"}
        else:
            assert "ASSISTANT_MAIL_REPLY" in user
            reference = next(msg["content"] for msg in messages if "以下为引用的收件材料" in str(msg["content"]) and msg["role"] == "user")
            (original,) = json.loads(reference.split("\n", 1)[1])
            assert "ASSISTANT_MAIL_QUESTION" in original["content"]
            letter = {"reply_to_inbox_id": original["inbox_id"], "title": "回复会议确认", "content": "ASSISTANT_MAIL_ANSWER 时间可以。"}
        if "mail-send" not in results:
            self.write_tool("mail-send", "send_to_assistant", letter)
        elif "mail-receipt" not in results:
            received = json.loads(results["mail-send"])
            expected = contact["uid"] if "recipient_uid" in letter else original["sender"]["uid"]
            assert received["status"] == "received" and received["recipient_uid"] == expected
            self.write_tool("mail-receipt", "send", {"content": "站内信已投递到收件箱。"})
        else:
            self.write_completion([], content="MAIL_SENT")

    def write_attention_completion(self, scenario: str, results: dict, functions: dict):
        """构造根等待、子级回答与孙级审批，恢复后核对精确任务结果。"""
        if "ASSISTANT_ATTENTION_GRANDCHILD" in scenario:
            if "attention-execute" not in results:
                self.write_tool("attention-execute", "execute", {"command": "printf ASSISTANT_ATTENTION_APPROVED"})
            else:
                assert "ASSISTANT_ATTENTION_APPROVED" in str(results["attention-execute"])
                self.write_completion([], content="ASSISTANT_ATTENTION_GRANDCHILD_RESULT")
            return
        if "create_session" not in functions:
            assert "attention-load" not in results
            self.write_tool("attention-load", "load_plugin", {"plugin_id": "session-cooperation"})
            return
        is_child = "ASSISTANT_ATTENTION_CHILD" in scenario
        target = "grandchild" if is_child else "child"
        create, wait = f"attention-{target}", f"attention-{target}-wait"
        if create not in results:
            self.write_tool(
                create, "create_session", {"title": f"attention_{target}", "description": f"ASSISTANT_ATTENTION_{target.upper()}"}
            )
        elif is_child and "attention-answer" not in results:
            self.ask_format("attention-answer", "attention-choice", "请确认后代任务的输出格式")
        elif wait not in results:
            self.write_tool(wait, "wait", {"timeout_seconds": 600})
        else:
            result = json.loads(results[wait])["results"][0]
            assert result["input_id"] == json.loads(results[create])["input_id"]
            assert result["output"] == f"ASSISTANT_ATTENTION_{target.upper()}_RESULT"
            self.write_completion([], content="ASSISTANT_ATTENTION_CHILD_RESULT" if is_child else "ASSISTANT_ATTENTION_ROOT_RESULT")

    def ask_format(self, call_id, question_id, question):
        """用同一组选项验证委派任务的人工等待与恢复。"""
        options = [{"label": "简短记录", "value": "short"}, {"label": "详细说明", "value": "long"}]
        fields = {"question_id": question_id, "question": question, "options": options}
        self.write_tool(call_id, "ask_user_question", {"questions": [fields]})

    def deliver(self, results, call_id, text):
        """首次发送后只结束模型调用，确认是否交付由测试读取实际记录。"""
        if call_id in results:
            self.write_completion([], content="ASSISTANT_INTERNAL_FINAL_CONTENT")
        else:
            self.write_tool(call_id, "send", {"content": text})

    def write_attention_notice(self, user, results):
        """先读实际等待点，仅向用户转述对应的人工作业。"""
        if isinstance(user, list):
            user = "".join(block["text"] for block in user if block.get("type") == "text")
        observation = json.loads(user.split("观察事实：", 1)[1].splitlines()[0])
        assert observation["trigger"] == "task_requires_action"
        if "attention-result" not in results:
            self.write_tool("attention-result", "get_result", {"turn_id": observation["target_turn_id"]})
        elif "attention-delivery" not in results:
            current = json.loads(results["attention-result"])
            point = current["waitpoint"]
            assert current["status"] == "waiting" and point["id"] == observation["waitpoint_id"]
            if point["kind"] == "answer":
                content = point["questions"][0]["question"]
            else:
                assert point["kind"] == "approval"
                content = "请审批孙级任务的命令执行。"
            self.write_tool("attention-delivery", "send", {"content": content})
        else:
            self.write_completion([], content="ASSISTANT_ATTENTION_NOTICE_END")

    def write_tool(self, call_id, name, arguments):
        """以模型协议返回当前步骤的一次工具调用。"""
        self.write_completion([(call_id, name, arguments)])


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8777), AssistantReplayHandler).serve_forever()
