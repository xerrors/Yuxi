"""会话历史协议的输入范围、预览及 UTF-8 响应预算。"""

import json
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.utils import count_tokens_approximately, trim_messages

from yuxi.modules.agents.message_preview import build_message_search_snippet
from yuxi.modules.agents.models.messages import MODEL_AUDIT_MESSAGE_TYPE
from yuxi.modules.agents.repositories.messages import MessageRepository
from yuxi.modules.agents.repositories.thread_history import ThreadHistoryRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.tool_results import normalize_tool_result
from yuxi.modules.models.tables import is_sensitive_config_key
from yuxi.shared.strings import truncate_utf8

# ==== 历史对话检索参数 ====
HISTORY_SEARCH_MAX_LIMIT = 10  # 单次历史搜索最多返回的消息条数。
HISTORY_SEARCH_QUERY_MAX_CHARS = 256  # 历史搜索关键词允许的最大字符数。
HISTORY_SEARCH_SNIPPET_MAX_BYTES = 512  # 单条搜索结果摘要的最大 UTF-8 字节数。
HISTORY_SEARCH_RESPONSE_MAX_BYTES = 16 * 1024  # 历史搜索完整 JSON 响应的最大字节数。
HISTORY_READ_MAX_LIMIT = 20  # 单次历史读取最多返回的消息条数。
HISTORY_MESSAGE_MAX_BYTES = 8 * 1024  # 单条历史消息正文的最大 UTF-8 字节数。
HISTORY_MESSAGES_MAX_BYTES = 32 * 1024  # 一次历史读取中全部消息正文的合计字节上限。
HISTORY_TOOL_CALL_MAX_COUNT = 10  # 显式读取工具调用时最多返回的记录数。
HISTORY_TOOL_CALL_MAX_BYTES = 4 * 1024  # 单条工具调用序列化后的最大字节数。
HISTORY_TOOL_CALLS_MAX_BYTES = 16 * 1024  # 一次历史读取中全部工具调用的合计字节上限。
HISTORY_READ_RESPONSE_MAX_BYTES = 64 * 1024  # 历史读取完整 JSON 响应的最大字节数。


def _json_size(value: object) -> int:
    """计算协议 JSON 的 UTF-8 字节数。"""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))


class ThreadHistoryService:
    """从已授权持久行装配受预算约束的会话历史响应。"""

    def __init__(self, db):
        """绑定查询仓储，不提交事务。"""
        self.repository = ThreadHistoryRepository(db)
        self.messages = MessageRepository(db)

    async def load_assistant_recent_dialogue(self, *, uid: str, thread_id: str, exclude_turn_id: str) -> list[HumanMessage | AIMessage]:
        """按约三千 token 预算装配本助理新 Turn 的近期纯文字对话。"""
        max_tokens = 3000
        # 只读最近候选，避免为短上下文拉取大量旧正文。
        rows = await self.repository.recent_assistant_dialogue(uid=uid, thread_id=thread_id, exclude_turn_id=exclude_turn_id, limit=100)
        messages = []
        for row in rows:
            message_type = HumanMessage if row.role == "user" else AIMessage
            messages.append(message_type(content=row.content))
        return trim_messages(
            messages,
            max_tokens=max_tokens,
            token_counter=count_tokens_approximately,
            strategy="last",
            allow_partial=True,
            text_splitter=list,
        )

    async def search_messages(self, *, uid: str, app_id: str | None = None, query: str, limit: int = 5) -> dict:
        """搜索当前用户可见的普通主 Agent 历史消息。"""
        normalized_query = str(query or "").strip()
        if not normalized_query:
            raise ValueError("query 不能为空")
        if len(normalized_query) > HISTORY_SEARCH_QUERY_MAX_CHARS:
            raise ValueError(f"query 最多 {HISTORY_SEARCH_QUERY_MAX_CHARS} 个字符")
        bounded_limit = max(1, min(int(limit), HISTORY_SEARCH_MAX_LIMIT))
        rows = await self.repository.search(uid=uid, app_id=app_id, query=normalized_query, limit=bounded_limit)

        items: list[dict] = []
        response_truncated = False
        for row in rows:
            snippet = build_message_search_snippet(row.content, normalized_query)
            snippet, snippet_truncated = truncate_utf8(snippet, HISTORY_SEARCH_SNIPPET_MAX_BYTES)
            item = {
                "thread_id": row.thread_id,
                "title": row.title,
                "message_id": row.id,
                "role": row.role,
                "content": snippet,
            }
            if row.input_source:
                item["input_source"] = row.input_source
            if snippet_truncated:
                item["truncated"] = True
            items.append(item)
            if _json_size({"items": items}) > HISTORY_SEARCH_RESPONSE_MAX_BYTES:
                items.pop()
                response_truncated = True
                break
        response = {"items": items}
        if response_truncated:
            response["truncated"] = True
        return response

    async def read_messages(
        self,
        *,
        uid: str,
        thread_id: str,
        app_id: str | None = None,
        message_id: int | None = None,
        turn_id: str | None = None,
        input_id: str | None = None,
        limit: int = 1,
        include_tools: bool = False,
    ) -> dict:
        """读取已授权会话最新正文、消息窗口或指定轮次的有界历史。"""
        bounded_limit = max(1, min(int(limit), HISTORY_READ_MAX_LIMIT))
        if any(work_id is not None and not work_id.strip() for work_id in (input_id, turn_id)):
            raise ValueError("input_id 和 turn_id 不能为空")
        if input_id is not None and turn_id is not None:
            raise ValueError("input_id 和 turn_id 只能指定一个")

        task = None
        if input_id is not None or turn_id is not None:
            task = await self.repository.task_row(ActorScope(uid=uid, app_id=app_id), input_id=input_id, turn_id=turn_id)
            if task is None or task.thread_id != thread_id:
                raise ValueError("任务不存在或不属于可读会话")
            turn_id = task.turn_id

        agent_session, rows = await self.repository.read(
            uid=uid,
            app_id=app_id,
            thread_id=thread_id,
            message_id=message_id,
            task=task,
            limit=bounded_limit,
            include_tools=include_tools,
        )

        messages = self._serialize_messages(rows)
        tool_calls, tools_truncated = [], False
        if include_tools:
            tool_message_ids = [row.id for row in rows if row.message_type == MODEL_AUDIT_MESSAGE_TYPE]
            turn_ids = [turn_id] if turn_id is not None else list(dict.fromkeys(row.turn_id for row in rows if row.turn_id))
            if turn_ids:
                ids = await self.repository.proven_tool_message_ids(
                    session_record_id=agent_session.id, turn_ids=turn_ids, limit=HISTORY_TOOL_CALL_MAX_COUNT + 1
                )
                tool_message_ids = list(dict.fromkeys([*tool_message_ids, *ids]))
            tool_calls, tools_truncated = await self._serialize_tool_calls(tool_message_ids)
        is_truncated = tools_truncated or any(item.get("truncated") for item in messages)
        payload = {
            "thread_id": agent_session.thread_id,
            "title": agent_session.title,
            "messages": messages,
            "tool_calls": tool_calls,
        }
        if is_truncated:
            payload["truncated"] = True
        if task is not None:
            result = task_result(task)
            error = result["error"]
            if error:
                error["message"], truncated = truncate_utf8(error["message"], 512)
                if truncated:
                    payload["truncated"] = True
            payload.update(input_id=result["input_id"], turn_id=result["turn_id"], task_status=result["status"], error=error)
        self._fit_read_response(payload)
        return payload

    @staticmethod
    def _serialize_messages(rows: list) -> list[dict]:
        """按单条及总正文预算装配历史消息。"""
        messages: list[dict] = []
        remaining = HISTORY_MESSAGES_MAX_BYTES
        for row in rows:
            content_budget = min(HISTORY_MESSAGE_MAX_BYTES, remaining)
            content, truncated = truncate_utf8(row.content, content_budget)
            remaining = max(0, remaining - len(content.encode("utf-8")))
            msg_item = {
                "message_id": row.id,
                "role": row.role,
                "content": content,
            }
            if row.turn_id is not None:
                msg_item["turn_id"] = row.turn_id
            if row.input_source:
                msg_item["input_source"] = row.input_source
            if truncated:
                msg_item["truncated"] = True
            messages.append(msg_item)
        return messages

    async def _serialize_tool_calls(
        self,
        message_ids: list[int],
    ) -> tuple[list[dict], bool]:
        """按数量和字节预算装配显式请求的工具调用。"""
        if not message_ids:
            return [], False
        rows = await self.messages.list_tool_executions(message_ids, limit=HISTORY_TOOL_CALL_MAX_COUNT + 1)
        truncated = len(rows) > HISTORY_TOOL_CALL_MAX_COUNT
        tool_calls: list[dict] = []
        used_bytes = 0
        for row in rows[:HISTORY_TOOL_CALL_MAX_COUNT]:
            metadata = row.extra_metadata or {}
            tool_input = json.dumps(_redact_tool_data(metadata.get("input") or {}), ensure_ascii=False, separators=(",", ":"))
            tool_input, input_truncated = truncate_utf8(tool_input, 1024)
            output_text = normalize_tool_result(_redact_tool_data(metadata.get("output"))).audit_content
            tool_output, output_truncated = truncate_utf8(output_text, 2048)
            error, error_truncated = truncate_utf8(_redact_tool_data(metadata.get("error_message")), 512)
            tool_item = {
                "tool_call_id": row.operation_id,
                "name": metadata["tool_name"],
                "input": tool_input,
                "output": tool_output,
                "status": row.execution_status,
                "error": error,
            }
            if input_truncated or output_truncated or error_truncated:
                tool_item["truncated"] = True
            item_size = _json_size(tool_item)
            if item_size > HISTORY_TOOL_CALL_MAX_BYTES or used_bytes + item_size > HISTORY_TOOL_CALLS_MAX_BYTES:
                truncated = True
                break
            used_bytes += item_size
            tool_calls.append(tool_item)
        return tool_calls, truncated

    @staticmethod
    def _fit_read_response(payload: dict) -> None:
        """确保历史读取最终 JSON 响应不超过协议预算。"""
        while _json_size(payload) > HISTORY_READ_RESPONSE_MAX_BYTES and payload["tool_calls"]:
            payload["tool_calls"].pop()
            payload["truncated"] = True
        while _json_size(payload) > HISTORY_READ_RESPONSE_MAX_BYTES and payload["messages"]:
            payload["messages"].pop(0)
            payload["truncated"] = True


def task_result(row) -> dict:
    """读取任务状态，并核对结果正文所属的会话、Turn 和 Run。"""
    if row is None:
        raise ValueError("任务不存在或不属于当前用户与 APP 授权范围")
    if row.message_id is not None and (
        row.message_turn_id != row.turn_id or row.message_run_id != row.run_id or row.message_session_record_id != row.session_record_id
    ):
        raise ValueError("协作结果消息的 Turn/Run 归属不一致")
    status = row.turn_status if row.turn_id else row.input_status
    return {
        "thread_id": row.thread_id,
        "input_id": row.input_id,
        "turn_id": row.turn_id,
        "status": status,
        "terminal": status in {"completed", "failed", "cancelled"},
        "output": row.output,
        "error": {"type": row.error_type, "message": row.error_message} if row.error_type else None,
    }


def _redact_tool_data(value: Any) -> Any:
    """遮蔽工具结构化数据中的常见凭据字段。"""
    if isinstance(value, dict):
        return {key: "[REDACTED]" if is_sensitive_config_key(str(key)) else _redact_tool_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_tool_data(item) for item in value]
    if not isinstance(value, str) or not value.lstrip().startswith(("{", "[")):
        return value
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return value
    redacted = _redact_tool_data(parsed)
    return value if parsed == redacted else json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
