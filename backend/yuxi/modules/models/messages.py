"""模型提示消息的组合。"""

from langchain_core.messages import SystemMessage


def append_system_prompt(message: SystemMessage | None, prompt: str) -> SystemMessage:
    """保留原有内容块，将提示追加为独立的文本块。"""
    blocks = message.content_blocks if message is not None else []
    return SystemMessage(content_blocks=[*blocks, {"type": "text", "text": f"\n\n{prompt}" if blocks else prompt}])
