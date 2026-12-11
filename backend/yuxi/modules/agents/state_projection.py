"""从 checkpoint 数据派生状态面板与等待点载荷。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from yuxi.modules.agents.tool_results import json_safe

if TYPE_CHECKING:
    from yuxi.modules.agents.runtime.state import AgentStatePayload


def extract_agent_state(values: dict) -> AgentStatePayload:
    """从 LangGraph state 中提取面板所需的字段。"""
    if not isinstance(values, dict):
        return {"artifacts": [], "cooperation": {"sessions": []}, "token_usage": None, "warnings": []}

    artifacts = values.get("artifacts")
    token_usage = values.get("token_usage")
    return {
        "warnings": values.get("warnings", []),
        "artifacts": list(artifacts) if artifacts else [],
        "cooperation": {"sessions": []},
        "token_usage": dict(token_usage) if isinstance(token_usage, dict) else None,
    }


def build_pending_interrupt_payload(interrupts: list, thread_id: str) -> dict[str, Any]:
    """将 checkpoint 中断列表转换为前端可恢复的统一载荷；多个协作等待聚合为一次恢复。"""
    coerced_items = [_coerce_interrupt_payload(item) for item in interrupts]
    if len(coerced_items) > 1 and not all(item.get("kind") == "cooperation" for item in coerced_items):
        # 并行等待只有全为协作等待才有统一恢复入口；混合或重复的审批/回答显式失败优于静默丢弃。
        raise ValueError("同一轮并行产生了多个等待点，只有全部为协作等待才能聚合恢复")
    if coerced_items[0].get("kind") == "cooperation":
        waits = [_cooperation_wait_entry(info, coerced) for info, coerced in zip(interrupts, coerced_items)]
        return {"status": "cooperation_waiting", "thread_id": thread_id, "waits": waits}

    payload = coerced_items[0]
    approval = _build_tool_approval_payload(payload)
    if approval is not None:
        return {"status": "human_approval_required", "approval": approval, "thread_id": thread_id}

    # checkpoint 中的问题已在工具入口校验；投影不重新生成 ID 或修复参数。
    questions = payload.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("提问等待点缺少标准 questions 列表")
    return {
        "status": "ask_user_question_required",
        "questions": questions,
        "source": str(payload.get("source") or payload.get("tool_name") or "interrupt"),
        "thread_id": thread_id,
    }


def _coerce_interrupt_payload(info: Any) -> dict:
    """将 LangGraph interrupt 对象转换为 dict 结构。"""
    if isinstance(info, dict):
        return info

    payload = getattr(info, "value", None)
    if isinstance(payload, dict):
        return payload

    questions = getattr(info, "questions", None)
    source = getattr(info, "source", None)
    result: dict[str, Any] = {}
    if isinstance(questions, list):
        result["questions"] = questions
    if isinstance(source, str) and source.strip():
        result["source"] = source
    return result


def _build_tool_approval_payload(payload: dict) -> dict[str, Any] | None:
    """提取一一对应的工具请求和审批配置。"""
    action_requests = payload.get("action_requests")
    review_configs = payload.get("review_configs")
    if not isinstance(action_requests, list) or not isinstance(review_configs, list):
        return None
    if not action_requests or len(action_requests) != len(review_configs):
        return None
    return {
        "action_requests": json_safe(action_requests),
        "review_configs": json_safe(review_configs),
    }


def _cooperation_wait_entry(info: Any, coerced: dict) -> dict:
    """把单个协作等待固定为携带中断 ID 的恢复条目。"""
    interrupt_id = getattr(info, "id", None)
    if not isinstance(interrupt_id, str) or not interrupt_id:
        raise ValueError("协作等待缺少可恢复的中断 ID")
    target = (
        {"target_inputs": coerced["target_inputs"]}
        if "target_inputs" in coerced
        else {"target_sessions": coerced["target_sessions"], "after_cursor": coerced["after_cursor"]}
    )
    return {"interrupt_id": interrupt_id, **target, "deadline": coerced["deadline"]}
