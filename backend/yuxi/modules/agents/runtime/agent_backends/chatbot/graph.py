from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import before_model
from langchain_core.messages import HumanMessage

from yuxi.infrastructure.postgres.checkpointer import get_langgraph_checkpointer
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.runtime.agent_backends.chatbot.context import ChatBotContext
from yuxi.modules.agents.runtime.agent_backends.chatbot.prompt import build_prompt_with_context
from yuxi.modules.agents.runtime.agent_backends.chatbot.state import ChatBotState
from yuxi.modules.agents.runtime.base import BaseAgent
from yuxi.modules.agents.runtime.checkpoint_cleanup import CheckpointCleanupModel
from yuxi.modules.agents.runtime.context import DEFAULT_TOOL_RESULT_EVICTION_K_TOKENS
from yuxi.modules.agents.runtime.middlewares import (
    ImageInputCompatibilityMiddleware,
    NetworkRetryMiddleware,
    SteerMiddleware,
    TokenUsageMiddleware,
    ToolErrorGuardMiddleware,
    create_memory_middleware,
    create_summary_middleware_from_context,
    create_tool_media_middleware,
)
from yuxi.modules.agents.runtime.middlewares.authorization import RuntimeAuthorizationMiddleware
from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.middlewares.filesystem import create_agent_filesystem_middleware
from yuxi.modules.agents.runtime.middlewares.plugins import PluginLoaderMiddleware, PluginMiddleware
from yuxi.modules.agents.runtime.middlewares.skills import SkillsMiddleware
from yuxi.modules.agents.runtime.tool_approval import create_tool_approval_middleware, normalize_tool_approval_mode
from yuxi.modules.agents.runtime.workspace_files import create_agent_file_backend
from yuxi.modules.extensions.plugins.registry import get_plugins
from yuxi.modules.extensions.skills.runtime import sync_agent_context_skills
from yuxi.modules.extensions.tools.runtime import resolve_configured_runtime_tools
from yuxi.modules.models.chat import load_chat_model, resolve_chat_model_spec
from yuxi.modules.workspace.runtime_paths import runtime_workdir_path


async def _build_middlewares(context, file_backend, *, cleanup_model=None):
    """构建中间件列表"""
    middlewares = [
        # 最外层隔离普通工具异常，保留取消与 interrupt 的传播。
        ToolErrorGuardMiddleware(),
    ]
    # 图片落盘在 Guard 内层，发布的结果携带保存路径。没有 Workdir 时工厂返回 None。
    tool_media_middleware = create_tool_media_middleware(context)
    if tool_media_middleware:
        middlewares.append(tool_media_middleware)
    middlewares.append(SteerMiddleware())

    token_limit = getattr(context, "tool_token_limit", DEFAULT_TOOL_RESULT_EVICTION_K_TOKENS) * 1024
    middlewares.append(create_agent_filesystem_middleware(token_limit, backend=file_backend))
    if cleanup_model is None and context.run_id:
        middlewares.append(CommandMiddleware())

    middlewares.extend([SkillsMiddleware(), PluginLoaderMiddleware()])
    selected_plugins = set(getattr(context, "plugins", []))
    middlewares.extend(PluginMiddleware(plugin) for plugin in get_plugins() if plugin.plugin_id in selected_plugins)
    memory_middleware = None if cleanup_model else await create_memory_middleware(context)
    if memory_middleware:
        middlewares.append(memory_middleware)
    # 取消清理图也要注册持久 Run 的模型前节点，才能读取已有 checkpoint。
    if context.run_id and getattr(context, "uid", None):
        middlewares.append(_receive_session_messages)
    middlewares.extend(
        [
            create_summary_middleware_from_context(context, backend=file_backend, model=cleanup_model or None),
            PatchToolCallsMiddleware(),
            # 网络类错误(断网/连接抖动)按预算(默认600s)持续重试，非网络错误按 max_retries
            # 次数重试——两者合并进 NetworkRetryMiddleware，避免拆成两个中间件后因装配顺序
            # 或外层重试网络错误而放大预算。
            NetworkRetryMiddleware(
                max_retries=getattr(context, "model_retry_times", 2),
            ),
        ]
    )
    approval_middleware = create_tool_approval_middleware(
        normalize_tool_approval_mode(getattr(context, "tool_approval_mode", "default")),
        current_project_path=runtime_workdir_path(context.workdir_relative_path),
    )
    if approval_middleware:
        middlewares.append(approval_middleware)
    # after_model 按逆序执行，授权必须先于审批产生等待点。
    middlewares.append(RuntimeAuthorizationMiddleware())
    # 图片回退读取授权过滤后的工具集，保持与实际模型请求一致。
    middlewares.append(ImageInputCompatibilityMiddleware())
    # 统计经过授权和图片转换后实际交给 provider 的请求。
    middlewares.append(TokenUsageMiddleware())
    names = [tool.name for middleware in middlewares for tool in getattr(middleware, "tools", [])]
    if len(names) != len(set(names)):
        raise RuntimeError("插件与平台中间件工具名冲突")
    context.plugin_tool_names = {
        tool.name for middleware in middlewares if isinstance(middleware, PluginMiddleware) for tool in middleware.tools
    }
    context.middleware_tool_names = {
        tool.name for middleware in middlewares if not isinstance(middleware, PluginMiddleware) for tool in getattr(middleware, "tools", [])
    }
    return middlewares


class ChatbotAgent(BaseAgent):
    name = "智能助手"
    description = "基础的对话机器人，可以回答问题，可在配置中启用需要的工具。"
    context_schema = ChatBotContext

    async def get_graph(self, *, context, checkpoint_only: bool = False):
        """构建执行图；checkpoint_only 仅供归属已验证的取消服务使用状态 API。"""
        if checkpoint_only:
            model = CheckpointCleanupModel()
            tools = []
            prompt = ""
            middlewares = await _build_middlewares(context, None, cleanup_model=model)
        else:
            if not getattr(context, "_runtime_prepared", False):
                raise ValueError("构图需要已准备的 Context")
            await sync_agent_context_skills(context)
            file_backend = create_agent_file_backend(uid=context.uid, workdir_path=context.workdir_relative_path)
            model = load_chat_model(
                fully_specified_name=resolve_chat_model_spec(context.model),
                session_id=context.thread_id,
                uid=context.uid,
                max_retries=0,
                metadata={"yuxi_session_model": True},
            )
            middlewares = await _build_middlewares(context, file_backend)
            tools = await resolve_configured_runtime_tools(context)
            prompt = build_prompt_with_context(context)
            for tool in tools:
                if tool.name in context.middleware_tool_names or tool.name in context.plugin_tool_names:
                    raise RuntimeError(f"工具名冲突：本地工具 {tool.name} 与中间件工具同名")
        return create_agent(
            model=model,
            tools=tools,
            system_prompt=prompt,
            middleware=middlewares,
            state_schema=ChatBotState,
            checkpointer=get_langgraph_checkpointer(pg_manager),
        )


# LangGraph 将中间件名写入模型前节点，保留旧名称以恢复已有 checkpoint。
@before_model(name="CooperationMiddleware")
async def _receive_session_messages(state, runtime):
    """检查持久 Run 能否继续，并将收到的会话消息写入图状态。"""
    from yuxi.modules.agents.services.cooperation import SessionCooperationService

    context = runtime.context
    async with pg_manager.get_async_session_context() as db:
        service = SessionCooperationService(db, run_id=context.run_id, uid=context.uid, worker_id=context.worker_id)
        events = await service.read_incoming_events(after=state.get("cooperation_cursor", 0))
        if not events:
            return None

        return {
            "cooperation_cursor": events[-1].id,
            "messages": [
                HumanMessage(
                    id=f"cooperation:{event.id}",
                    content=f"[Session {event.sender_thread_id} / {event.kind}] {event.content or event.payload}",
                    additional_kwargs={"cooperation_event_id": event.id},
                )
                for event in events
            ],
        }
