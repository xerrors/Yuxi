"""两个对话 Backend 共用的构图和执行中间件顺序。"""

from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents import create_agent

from yuxi.infrastructure.postgres.checkpointer import get_langgraph_checkpointer
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.runtime.checkpoint_cleanup import CheckpointCleanupModel
from yuxi.modules.agents.runtime.context import DEFAULT_TOOL_RESULT_EVICTION_K_TOKENS
from yuxi.modules.agents.runtime.middlewares import (
    ImageInputCompatibilityMiddleware,
    NetworkRetryMiddleware,
    SteerMiddleware,
    TokenUsageMiddleware,
    ToolErrorGuardMiddleware,
    create_summary_middleware_from_context,
    create_tool_media_middleware,
)
from yuxi.modules.agents.runtime.middlewares.authorization import RuntimeAuthorizationMiddleware
from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.middlewares.filesystem import YuxiFilesystemMiddleware
from yuxi.modules.agents.runtime.middlewares.memory import create_memory_middleware
from yuxi.modules.agents.runtime.middlewares.plugins import PluginLoaderMiddleware, PluginMiddleware
from yuxi.modules.agents.runtime.middlewares.skills import SkillsMiddleware
from yuxi.modules.agents.runtime.tool_approval import create_tool_approval_middleware, normalize_tool_approval_mode
from yuxi.modules.agents.runtime.workspace_files import create_agent_file_backend
from yuxi.modules.extensions.plugins.registry import get_plugins
from yuxi.modules.extensions.skills.runtime import sync_agent_context_skills
from yuxi.modules.extensions.tools.runtime import resolve_configured_runtime_tools
from yuxi.modules.models.chat import load_chat_model, resolve_chat_model_spec
from yuxi.modules.workspace.runtime_paths import runtime_workdir_path


async def build_agent_graph(
    context,
    *,
    prompt_builder,
    state_schema,
    middleware_builder,
    include_base_tools=True,
    checkpoint_only=False,
):
    """集中准备运行或清理所需资源，再按同一顺序装配 Backend 声明的能力。"""
    if checkpoint_only:
        model = cleanup_model = CheckpointCleanupModel()
        file_backend = None
        tools, prompt = [], ""
    else:
        if not getattr(context, "_runtime_prepared", False):
            raise ValueError("构图需要已准备的 Context")
        await sync_agent_context_skills(context)
        file_backend = create_agent_file_backend(uid=context.uid, workdir_path=context.workdir_relative_path)
        prompt = prompt_builder(context)
        model = load_chat_model(
            fully_specified_name=resolve_chat_model_spec(context.model),
            session_id=context.thread_id,
            uid=context.uid,
            max_retries=0,
            metadata={"yuxi_session_model": True},
        )
        cleanup_model = None

    middlewares = await middleware_builder(context, file_backend, cleanup_model=cleanup_model)
    if not checkpoint_only:
        tools = await resolve_configured_runtime_tools(context, include_base_tools=include_base_tools)
    owned = [tool.name for item in middlewares for tool in getattr(item, "tools", [])]
    names = set(owned)
    if len(names) != len(owned):
        raise RuntimeError("插件与平台中间件工具名冲突")
    for tool in tools:
        if tool.name in names:
            raise RuntimeError(f"工具名冲突：本地工具 {tool.name} 与 Backend 工具同名")
    return create_agent(
        model=model,
        tools=tools,
        system_prompt=prompt,
        middleware=middlewares,
        state_schema=state_schema,
        checkpointer=get_langgraph_checkpointer(pg_manager),
    )


async def build_agent_middlewares(
    context,
    file_backend,
    *,
    cleanup_model,
    middleware,
    file_tools=("ls", "read_file", "write_file", "edit_file", "glob", "grep"),
    memory_read_only=False,
    expose_plugin_activation=True,
):
    """按统一的执行顺序装配公共中间件与 Backend 专属能力。"""
    middlewares = [ToolErrorGuardMiddleware()]
    tool_media = create_tool_media_middleware(context)
    if tool_media:
        middlewares.append(tool_media)
    middlewares.append(SteerMiddleware())
    middlewares.append(
        YuxiFilesystemMiddleware(
            backend=file_backend,
            tools=list(file_tools),
            tool_token_limit_before_evict=getattr(context, "tool_token_limit", DEFAULT_TOOL_RESULT_EVICTION_K_TOKENS) * 1024,
        )
    )
    # 清理图只使用状态 API；命令工具留给真正执行的对话。
    if cleanup_model is None and context.run_id:
        middlewares.append(CommandMiddleware())
    middlewares.append(SkillsMiddleware())
    selected_plugins = set(getattr(context, "plugins", []))
    middlewares.append(PluginLoaderMiddleware(expose_activation_tool=expose_plugin_activation))
    middlewares.extend(PluginMiddleware(plugin) for plugin in get_plugins() if plugin.plugin_id in selected_plugins)
    memory = None if cleanup_model is not None else await create_memory_middleware(context, read_only=memory_read_only)
    if memory:
        middlewares.append(memory)
    # Backend 声明的中间件可能拥有节点；清理也保留节点，状态 API 不执行钩子。
    middlewares.extend(item for item in middleware if item is not None)
    middlewares.extend(
        [
            create_summary_middleware_from_context(context, backend=file_backend, model=cleanup_model or None),
            PatchToolCallsMiddleware(),
            # 网络错误重试预算与普通重试次数由同一个中间件拥有。
            NetworkRetryMiddleware(max_retries=getattr(context, "model_retry_times", 2)),
        ]
    )
    approval = create_tool_approval_middleware(
        normalize_tool_approval_mode(getattr(context, "tool_approval_mode", "default")),
        current_project_path=runtime_workdir_path(context.workdir_relative_path),
    )
    if approval:
        middlewares.append(approval)
    middlewares.extend(
        [
            # after_model 逆序执行；模型请求中授权过滤先于图片兼容和用量统计。
            RuntimeAuthorizationMiddleware(),
            ImageInputCompatibilityMiddleware(),
            TokenUsageMiddleware(),
        ]
    )
    context.plugin_tool_names = set()
    context.middleware_tool_names = set()
    for item in middlewares:
        tool_names = context.plugin_tool_names if isinstance(item, PluginMiddleware) else context.middleware_tool_names
        tool_names.update(tool.name for tool in getattr(item, "tools", []))
    return middlewares
