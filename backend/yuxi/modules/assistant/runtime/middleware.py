"""助理运行的工具装配与工作区上下文。"""

import asyncio
from typing import NotRequired

from deepagents.middleware._utils import append_to_system_message
from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage
from langgraph.config import get_config
from langgraph.types import Overwrite

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.services.thread_history import ThreadHistoryService
from yuxi.modules.assistant.runtime.mail import create_assistant_mail_tools
from yuxi.modules.assistant.runtime.tasks import create_assistant_task_tools
from yuxi.modules.assistant.runtime.wakeups import create_wakeup_tools
from yuxi.modules.assistant.runtime.workboard import validate_workboard_write
from yuxi.modules.assistant.services.workspace import load_assistant_workspace_prompt
from yuxi.modules.assistant.runtime.channels import list_message_channels
from yuxi.modules.extensions.tools.builtin.send import send
from yuxi.modules.extensions.tools.builtin.thread_history import read_thread_messages, search_thread_messages
from yuxi.shared.datetime import shanghai_now


class AssistantState(AgentState):
    """记录当前短上下文所属的业务 Turn。"""

    assistant_active_turn_id: NotRequired[str | None]
    resume_user_input: NotRequired[tuple[str, list[HumanMessage]] | None]


class AssistantMiddleware(AgentMiddleware):
    """集中装配助理工具，每次运行惰性读取并复用工作区快照。"""

    state_schema = AssistantState

    def __init__(self, context):
        """仅注册工具，不触盘，使 checkpoint 清理构图保持无副作用。"""
        super().__init__()
        self._prompt: str | None = None
        self._snapshot_key = None

        self.tools = (
            [*self.create_tools(), *create_assistant_task_tools()]
            if getattr(context, "run_id", None) and getattr(context, "uid", None)
            else []
        )

    @staticmethod
    def create_tools():
        """构造助理工具，供执行图装配和部署时的名称冲突检查使用。"""
        return [
            send,
            list_message_channels,
            search_thread_messages,
            read_thread_messages,
            *create_wakeup_tools(),
            *create_assistant_mail_tools(),
        ]

    async def awrap_tool_call(self, request, handler):
        """源文件提交后校验工作板格式。"""
        result = await handler(request)
        if request.tool_call.get("name") in {"write_file", "edit_file"}:
            self._prompt = None
        return await validate_workboard_write(request, result)

    async def abefore_agent(self, state, runtime):
        """新 Turn 一次加载近期文字，同 Turn 保持工作上下文。"""
        turn_id = get_config().get("metadata", {}).get("turn_id")
        if not turn_id:
            raise ValueError("Assistant 执行需要可信 turn_id")
        active_turn_id = state.get("assistant_active_turn_id")
        if active_turn_id == turn_id:
            return None

        context = runtime.context
        batch = context.input_messages
        if batch is None:
            raise ValueError("Assistant 新 Turn 缺少本批输入")
        async with pg_manager.get_async_session_context() as db:
            history = await ThreadHistoryService(db).load_assistant_recent_dialogue(
                uid=context.uid, thread_id=context.thread_id, exclude_turn_id=turn_id
            )
        # 输入已经由图合并；直接覆盖 reducer，避免旧摘要 cutoff 与技能作用于新工作。
        return {
            "assistant_active_turn_id": turn_id,
            "messages": Overwrite([*history, *batch]),
            "_summarization_event": None,
            "_summarization_session_id": None,
            "activated_plugins": Overwrite([]),
        }

    async def awrap_model_call(self, request, handler):
        """惰性读取可覆盖 checkpoint 从模型或工具节点继续的运行。"""
        context = request.runtime.context
        today = shanghai_now().date()
        snapshot_key = (context.uid, context.run_id, today)
        if self._prompt is None or self._snapshot_key != snapshot_key:
            self._prompt = await asyncio.to_thread(load_assistant_workspace_prompt, context.uid, today=today, focus=context.focus)
            self._snapshot_key = snapshot_key
        system = append_to_system_message(request.system_message, self._prompt) if self._prompt else request.system_message
        return await handler(request.override(system_message=system))
