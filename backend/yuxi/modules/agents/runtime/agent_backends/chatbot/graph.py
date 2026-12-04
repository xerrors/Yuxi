from contextlib import aclosing

from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents import create_agent
from langchain_core.messages import AIMessage

from yuxi.infrastructure.postgres.checkpointer import get_langgraph_checkpointer
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.runtime.agent_backends.chatbot.context import ChatBotContext
from yuxi.modules.agents.runtime.agent_backends.chatbot.prompt import build_prompt_with_context
from yuxi.modules.agents.runtime.agent_backends.chatbot.state import ChatBotState
from yuxi.modules.agents.runtime.base import BaseAgent, GraphExecutionResult
from yuxi.modules.agents.runtime.checkpoint_cleanup import CheckpointCleanupModel
from yuxi.modules.agents.runtime.context import DEFAULT_TOOL_RESULT_EVICTION_K_TOKENS, BaseContext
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
from yuxi.modules.agents.runtime.middlewares.cooperation import create_cooperation_middleware
from yuxi.modules.agents.runtime.middlewares.filesystem import create_agent_filesystem_middleware
from yuxi.modules.agents.runtime.middlewares.plugins import PluginLoaderMiddleware, PluginMiddleware
from yuxi.modules.agents.runtime.middlewares.skills import SkillsMiddleware
from yuxi.modules.agents.runtime.sandbox.backend import create_agent_composite_backend
from yuxi.modules.agents.runtime.sandbox.command_tools import EXECUTE_TOOL_NAME
from yuxi.modules.agents.runtime.sandbox.run_commands import RunCommands
from yuxi.modules.agents.runtime.tool_approval import create_tool_approval_middleware, normalize_tool_approval_mode
from yuxi.modules.extensions.plugins.registry import get_plugins
from yuxi.modules.extensions.skills.runtime import sync_agent_context_skills
from yuxi.modules.extensions.tools.runtime import resolve_configured_runtime_tools
from yuxi.modules.models.chat import load_chat_model, resolve_chat_model_spec
from yuxi.modules.workspace.runtime_paths import runtime_workdir_path


async def _build_middlewares(context, backend, *, commands: RunCommands | None = None, cleanup_model=None):
    """构建中间件列表"""
    middlewares = [
        # 最外层隔离普通工具异常，保留取消与 interrupt 的传播。
        ToolErrorGuardMiddleware(),
    ]
    # 图片落盘在 Guard 内层，发布的结果携带保存路径。没有 Workdir 时工厂返回 None。
    tool_media_middleware = create_tool_media_middleware(context)
    if tool_media_middleware:
        middlewares.append(tool_media_middleware)
    middlewares.extend(
        [
            SteerMiddleware(),
            create_agent_filesystem_middleware(
                getattr(context, "tool_token_limit", DEFAULT_TOOL_RESULT_EVICTION_K_TOKENS) * 1024,
                backend=backend,
                commands=commands,
            ),
            SkillsMiddleware(),
            PluginLoaderMiddleware(),
        ]
    )
    selected_plugins = set(getattr(context, "plugins", []))
    middlewares.extend(PluginMiddleware(plugin) for plugin in get_plugins() if plugin.plugin_id in selected_plugins)
    memory_middleware = None if cleanup_model else await create_memory_middleware(context)
    if memory_middleware:
        middlewares.append(memory_middleware)
    # 清理只调用状态 API，也必须保留持久 checkpoint 的协作节点和通道。
    cooperation_middleware = create_cooperation_middleware(context)
    if cooperation_middleware:
        middlewares.append(cooperation_middleware)
    middlewares.extend(
        [
            create_summary_middleware_from_context(context, backend=backend, model=cleanup_model)
            if cleanup_model
            else create_summary_middleware_from_context(context, backend=backend),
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

    async def get_graph(self, *, context, commands: RunCommands | None = None, checkpoint_only: bool = False, **kwargs):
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
            backend = create_agent_composite_backend(context)
            model = load_chat_model(
                fully_specified_name=resolve_chat_model_spec(context.model),
                session_id=context.thread_id,
                uid=context.uid,
                max_retries=0,
                metadata={"yuxi_session_model": True},
            )
            middlewares = await _build_middlewares(context, backend, commands=commands)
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

    async def _stream_input_with_state(
        self,
        graph_input,
        *,
        context: BaseContext,
        commands: RunCommands | None = None,
        on_prepared=None,
        **stream_options,
    ):
        """首次执行与接手续图共用一个图流，恢复时只读取接手者的结果。"""
        graph = await self.get_graph(context=context, commands=commands)
        config = self._graph_input_config(context, **stream_options)
        context.steer_before_model = False
        stream_config = config
        recovery_owner = None
        if commands is not None and commands.retry_command_ids:
            snapshot = await graph.aget_state(config)
            saved = set()
            if (snapshot.metadata or {}).get("yuxi_run_id") == commands.run_id:
                saved = {
                    commands.command_id(message.id, call["id"])
                    for message in snapshot.values.get("messages", ())
                    if isinstance(message, AIMessage) and message.id
                    for call in message.tool_calls
                    if call["name"] == EXECUTE_TOOL_NAME and call.get("id")
                }
            if not commands.retry_command_ids <= saved:
                raise RuntimeError("缺少覆盖已启动命令的原 Run checkpoint，无法安全恢复")
            # 同一 attempt 后续续图复用工具实例，只在接手时校验旧调用。
            commands.retry_command_ids.clear()
            if not snapshot.tasks or any(task.interrupts and not task.result for task in snapshot.tasks):
                yield GraphExecutionResult(checkpoint=snapshot)
                return

            # 固定根快照并继续未完成的任务，避免重放输入和已完成的并行写入。
            graph_input = None
            recovery_owner = {"yuxi_worker_id": commands.owner}
            stream_config = {
                **config,
                "metadata": {**config.get("metadata", {}), **recovery_owner},
                "configurable": {
                    **config["configurable"],
                    "checkpoint_ns": "",
                    "checkpoint_map": {"": snapshot.config["configurable"]["checkpoint_id"]},
                },
            }

        events = self._stream_graph_events(graph, graph_input, context=context, config=stream_config, on_prepared=on_prepared)
        async with aclosing(events) as stream:
            async for event in stream:
                yield event

        if recovery_owner is None:
            checkpoint = await graph.aget_state(config)
        else:
            # 旧 attempt 可能迟交 checkpoint，按接手者的身份读回本次结果。
            async with aclosing(graph.aget_state_history(config, filter=recovery_owner, limit=1)) as history:
                checkpoint = await anext(history, None)
            if checkpoint is None:
                raise RuntimeError("恢复执行缺少本 attempt 的最终 checkpoint")
        yield GraphExecutionResult(checkpoint=checkpoint, steer_before_model=context.steer_before_model)
