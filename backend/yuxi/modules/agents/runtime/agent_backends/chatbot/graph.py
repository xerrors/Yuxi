from contextlib import asynccontextmanager
from functools import partial

from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import before_model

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
    ToolMediaPersistMiddleware,
    create_memory_middleware,
    create_summary_middleware_from_context,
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
from yuxi.modules.models.chat import load_chat_model
from yuxi.modules.workspace.runtime_paths import runtime_workdir_path


async def _build_middlewares(context, file_backend, *, cleanup_model=None):
    """构建中间件列表"""
    middlewares = [
        # 最外层隔离普通工具异常，保留取消与 interrupt 的传播。
        ToolErrorGuardMiddleware(),
    ]
    # 清理图不写文件。正常图在 Guard 发布结果前保存图片。
    if file_backend is not None:
        middlewares.append(ToolMediaPersistMiddleware(workdir_path=context.workdir_relative_path, backend=file_backend))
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
    if context.run_id and getattr(context, "uid", None):
        middlewares.append(_check_running_session)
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
            file_backend = create_agent_file_backend(
                uid=context.uid,
                workdir_path=context.workdir_relative_path,
                write_lease=partial(
                    _file_write_lease, uid=context.uid, thread_id=context.thread_id, run_id=context.run_id, worker_id=context.worker_id
                ),
            )
            model = load_chat_model(
                fully_specified_name=context.model,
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


@before_model
async def _check_running_session(state, runtime):
    """每次请求模型前复查执行租约和整树停止意图。"""
    from yuxi.modules.agents.services.turns import require_running_session

    context = runtime.context
    async with pg_manager.get_async_session_context() as db:
        await require_running_session(db, run_id=context.run_id, uid=context.uid, worker_id=context.worker_id)


@asynccontextmanager
async def _file_write_lease(*, uid: str, thread_id: str, run_id: str, worker_id: str):
    """取消和整树停止先锁会话。按同一顺序锁住会话和 Run，单个文件发布或放弃后释放。"""
    from yuxi.modules.agents.services.turns import lock_file_writer

    async with pg_manager.get_async_session_context() as db:
        run = await lock_file_writer(db, uid=uid, thread_id=thread_id, run_id=run_id, worker_id=worker_id)
        yield run.lease_expires_at
