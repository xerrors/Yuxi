"""通用输入的来源分类和独立消费规则。"""

DIRECT_INPUT_SOURCES = ("chat", "public_api", "assistant_channel")
ROUTED_INPUT_SOURCES = ("assistant_channel", "assistant_wakeup")
INDEPENDENT_EXECUTION_MODE = "independent"


def requires_separate_turn(origin) -> bool:
    """渠道来源或明确标记为独立执行的输入不得被网页追加接管。"""
    return origin.source in ROUTED_INPUT_SOURCES or (origin.input_payload or {}).get("execution_mode") == INDEPENDENT_EXECUTION_MODE
