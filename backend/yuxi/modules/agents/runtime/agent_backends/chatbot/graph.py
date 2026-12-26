from langchain.agents.middleware import before_model

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.runtime.agent_backends.chatbot.context import ChatBotContext
from yuxi.modules.agents.runtime.agent_backends.chatbot.prompt import build_prompt_with_context
from yuxi.modules.agents.runtime.agent_backends.chatbot.state import ChatBotState
from yuxi.modules.agents.runtime.base import BaseAgent
from yuxi.modules.agents.runtime.graph import build_agent_graph, build_agent_middlewares


class ChatbotAgent(BaseAgent):
    name = "智能助手"
    description = "基础的对话机器人，可以回答问题，可在配置中启用需要的工具。"
    context_schema = ChatBotContext

    async def get_graph(self, *, context, checkpoint_only: bool = False):
        """构建执行图；checkpoint_only 仅供归属已验证的取消服务使用状态 API。"""
        return await build_agent_graph(
            context,
            prompt_builder=build_prompt_with_context,
            state_schema=ChatBotState,
            middleware_builder=build_chatbot_middlewares,
            checkpoint_only=checkpoint_only,
        )


@before_model
async def _check_running_session(state, runtime):
    """每次请求模型前复查执行租约和整树停止意图。"""
    from yuxi.modules.agents.services.turns import require_running_session

    context = runtime.context
    async with pg_manager.get_async_session_context() as db:
        await require_running_session(db, run_id=context.run_id, uid=context.uid, worker_id=context.worker_id)


async def build_chatbot_middlewares(context, file_backend, *, cleanup_model=None):
    """普通智能助手在每次模型请求前复核执行权。"""
    return await build_agent_middlewares(
        context,
        file_backend,
        cleanup_model=cleanup_model,
        middleware=(_check_running_session,) if cleanup_model is None and context.run_id else (),
    )
