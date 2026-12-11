from typing import Annotated, NotRequired, TypedDict

from langchain.messages import HumanMessage

from yuxi.modules.agents.runtime.state import BaseState


class ReportedCooperationResults(TypedDict):
    """当前 Turn 已经交付给模型的任务终态。"""

    turn_id: str
    result_keys: list[str]


def merge_reported_cooperation_results(
    current: ReportedCooperationResults | None, update: ReportedCooperationResults
) -> ReportedCooperationResults:
    """合并同一 Turn 并行工具已交付的结果，新 Turn 清除上一轮的集合。"""
    if not current or current["turn_id"] != update["turn_id"]:
        return update
    return {"turn_id": update["turn_id"], "result_keys": list(dict.fromkeys([*current["result_keys"], *update["result_keys"]]))}


class ChatBotState(BaseState):
    """对话执行图与取消清理图共用的 checkpoint 状态。"""

    cooperation_cursor: int
    reported_cooperation_results: NotRequired[Annotated[ReportedCooperationResults, merge_reported_cooperation_results]]
    resume_user_input: NotRequired[tuple[str, list[HumanMessage]] | None]
