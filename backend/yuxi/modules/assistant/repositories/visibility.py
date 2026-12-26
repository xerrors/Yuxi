"""主聊天、历史、未读和最近文件共用的助理可见性条件。"""

from sqlalchemy import and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONPATH, aggregate_order_by

from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.repositories.messages import (
    has_channel_delivery,
    published_send_condition,
    published_send_file_condition,
    published_tool_result_json,
)
from yuxi.modules.assistant.repositories.bindings import registered_assistant_agent, registered_assistant_main_thread

__all__ = [
    "assistant_history_condition",
    "assistant_internal_input_condition",
    "published_send_condition",
    "published_send_file_condition",
    "published_delivery_condition",
    "published_delivery_text",
]


def assistant_history_condition():
    """独立助理会话和主会话树都只展示显式交付的正文。"""
    return or_(registered_assistant_agent(Session.agent_id), registered_assistant_main_thread(Session.tree_root_thread_id))


def assistant_internal_input_condition(origin):
    """按 Input 或 Run 的持久来源识别助理主聊天隐藏的机器输入。"""
    return or_(
        and_(origin.source == "cooperation", origin.channel == "internal"),
        and_(
            origin.external_id.is_not(None),
            func.trim(origin.external_id) != "",
            or_(
                and_(origin.source == "assistant_wakeup", origin.channel == "internal"),
                and_(origin.source == "assistant_inbox", origin.channel.in_(("debug", "inbox"))),
                and_(origin.source == "scheduled_agent", origin.channel == "worker"),
            ),
        ),
    )


def published_delivery_condition():
    """主对话与历史共用交付范围，并兼容旧版已登记的交付记录。"""
    legacy = and_(Message.role == "assistant", Message.message_type == "assistant_briefing", has_channel_delivery())
    return or_(published_send_condition(), legacy)


def published_delivery_text():
    """主聊天按 parts 的展示顺序取文字，旧的纯文字交付使用顶层 content。"""
    body = published_tool_result_json()
    parts = func.jsonb_extract_path(body, "parts")
    texts = (
        func.jsonb_array_elements_text(func.jsonb_path_query_array(body, cast('$.parts[*] ? (@.type == "text").text', JSONPATH)))
        .table_valued("value", with_ordinality="ordinality")
        .render_derived()
    )
    part_text = select(func.string_agg(texts.c.value, aggregate_order_by("\n\n", texts.c.ordinality))).scalar_subquery()
    return case(
        (and_(func.jsonb_typeof(parts) == "array", func.jsonb_extract_path(parts, "0").is_not(None)), part_text),
        (func.jsonb_typeof(func.jsonb_extract_path(body, "content")) == "string", func.jsonb_extract_path_text(body, "content")),
    )
