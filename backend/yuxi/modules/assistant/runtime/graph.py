"""Assistant复用通用执行图，独立拥有提示词与工具装配。"""

from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field, fields
from typing import ClassVar

from yuxi.modules.agents.input_sources import DIRECT_INPUT_SOURCES
from yuxi.modules.agents.runtime.base import BaseAgent
from yuxi.modules.agents.runtime.context import BaseContext, ResourceSelection
from yuxi.modules.agents.runtime.graph import build_agent_graph, build_agent_middlewares
from yuxi.modules.agents.runtime.state import BaseState
from yuxi.modules.agents.runtime.tool_approval import ASSISTANT_TOOL_APPROVAL_MODE
from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware
from yuxi.modules.assistant.runtime.prompt import build_assistant_prompt
from yuxi.modules.assistant.services.conversation import with_referenced_letters

ASSISTANT_WEB_TOOLS = ("web_search", "web_fetch")


_BASE_CONTEXT_METADATA = {item.name: item.metadata for item in fields(BaseContext)}


@dataclass(kw_only=True)
class AssistantContext(BaseContext):
    """助理的默认能力选择，资源仍由通用授权流程解析。"""

    workspace_context_files: ClassVar[tuple[str, ...]] = ("USER.md",)
    tools: ResourceSelection = field(default_factory=lambda: list(ASSISTANT_WEB_TOOLS), metadata={"hide": True})
    # 历史输入未写入 Skills 时保留原有空选择，新任务在接收时解析默认值。
    skills: ResourceSelection = field(default_factory=list, metadata=_BASE_CONTEXT_METADATA["skills"])
    mcps: ResourceSelection = field(default_factory=list, metadata=_BASE_CONTEXT_METADATA["mcps"])
    # 助理固定使用当前用户可访问的全部知识库，设置界面不再提供选择。
    knowledges: ResourceSelection = field(default="all", metadata=_BASE_CONTEXT_METADATA["knowledges"])
    # 历史 Run 的快照省略插件时使用原有空选择；新输入在接收事务中冻结部署目录。
    plugins: list[str] = field(default_factory=list, metadata=_BASE_CONTEXT_METADATA["plugins"])
    preload_skills: ResourceSelection = field(default_factory=list, metadata=_BASE_CONTEXT_METADATA["preload_skills"])
    assistant_name: str = field(default="语析", metadata={"hide": True})
    # 助理固定完全授权；字段沿用基类的隐藏与不可配置声明，设置界面不提供选择。
    tool_approval_mode: str = field(default=ASSISTANT_TOOL_APPROVAL_MODE, metadata=_BASE_CONTEXT_METADATA["tool_approval_mode"])

    def update(self, data: dict):
        """旧快照与运行时输入都不能把助理审批改回人工审查。"""
        super().update({**data, "tool_approval_mode": ASSISTANT_TOOL_APPROVAL_MODE})

    # 以下字段来自本次 Run 的可信输入，不能通过会话配置或模型写入。
    focus: str = field(default="", init=False, repr=False, metadata={"configurable": False})
    input_messages: list | None = field(default=None, init=False, repr=False, metadata={"configurable": False})

    def prepare_input(self, messages) -> None:
        """只用本批经核验的本人输入定位工作区资料。"""
        self.focus = "\n".join(
            message.require_langchain_message().text
            for message in messages
            if (message.extra_metadata.get("input_source") or {}).get("source") in DIRECT_INPUT_SOURCES
        )


class Assistant(BaseAgent):
    """长期主对话使用专用沟通和独立根会话委派能力。"""

    name = "Assistant"
    description = "用户的个人对话与任务协调助理。"
    system_managed = True
    visible_in_directory = False
    context_schema = AssistantContext

    def public_definition_fields(self) -> dict:
        """为管理接口提供助理身份标识，字段由助理后端拥有。"""
        return {"is_assistant": True}

    @classmethod
    def platform_tool_names(cls) -> tuple[str, ...]:
        """返回部署边界需要预留的助理工具名称。"""
        return tuple(tool.name for tool in AssistantMiddleware.create_tools())

    async def initial_input_snapshot(self, *, db, agent_item, model_spec, tool_approval_mode):
        """冻结助理会话配置，保留助理专属模型和资源默认值。"""
        from yuxi.modules.assistant.services.configuration import initial_assistant_snapshot

        context = self.context_schema()
        context.update_config((agent_item.config_json or {}).get("context") or {})
        snapshot = {item.name: deepcopy(getattr(context, item.name)) for item in fields(context) if item.metadata.get("configurable", True)}
        return await initial_assistant_snapshot(db, agent_item, snapshot, model_spec)

    async def prepare_input_payload(
        self,
        *,
        db,
        agent_item,
        agent_session,
        current,
        source,
        event_type,
        model_spec,
        tool_approval_mode,
        mcps,
    ):
        """准备助理输入，沿用主会话模型、资源和审批策略。"""
        from yuxi.modules.assistant.services.configuration import assistant_input_config

        return await assistant_input_config(
            db,
            agent_item,
            agent_session,
            current=current,
            model_spec=model_spec,
            tool_approval_mode=tool_approval_mode,
            mcps=mcps,
        )

    async def publish_tool_result(self, *, db, run, message, result) -> None:
        """登记助理 send 工具产生的同事务渠道交付。"""
        from yuxi.modules.assistant.services.delivery import publish_reply

        await publish_reply(db, run, message, result)

    def prepare_resource_config(self, *, agent_item, config: dict) -> dict:
        """按助理定义补齐动态资源选择。"""
        from yuxi.bootstrap.capabilities import knowledge_enabled
        from yuxi.modules.assistant.services.configuration import assistant_resources

        prepared = {**config, **assistant_resources(agent_item, config)}
        if not knowledge_enabled():
            prepared["knowledges"] = []
        return prepared

    async def update_definition(self, *, db, repository, agent, changes: dict):
        """更新助理定义并同步主会话快照。"""
        from yuxi.modules.assistant.services.profile import update_assistant_definition

        return await update_assistant_definition(db, agent, changes)

    async def on_run_interrupted(self, *, run) -> None:
        """在助理子任务中断后尝试生成委派回报。"""
        from yuxi.modules.assistant.services.delegation_reports import try_report_delegation

        await try_report_delegation(turn_id=run.turn_id)

    async def on_turn_terminal(self, *, turn_id: str) -> None:
        """在助理子任务终态后尝试恢复委派等待点。"""
        from yuxi.modules.assistant.services.delegation_reports import try_report_delegation

        await try_report_delegation(turn_id=turn_id)

    async def navigation_title(self, *, db, agent_item, member) -> str | None:
        """助理主会话在导航中显示登记名称。"""
        from yuxi.modules.assistant.repositories.bindings import is_assistant_main_thread

        return agent_item.name if await is_assistant_main_thread(db, member.thread_id) else None

    async def schedule_job_details(self, *, db, user, agent_item, job) -> dict:
        """仅为已登记的本人助理提供固定授权和展示字段。"""
        from yuxi.modules.assistant.repositories.bindings import assistant_identity

        slug, name = await assistant_identity(db, user)
        if slug != agent_item.slug:
            return {}
        return {
            "is_assistant": True,
            "agent_name": name,
            "tool_approval_mode": ASSISTANT_TOOL_APPROVAL_MODE,
        }

    def schedule_tool_api_key_session_condition(self):
        """定时工具的 Key 仅允许在本人登记的主会话中使用。"""
        from yuxi.modules.assistant.repositories.bindings import registered_assistant_session

        return registered_assistant_session()

    async def schedule_tool_write_allowed(self, *, db, run) -> bool:
        """收件或后台唤醒只能读取任务，不能借此修改计划。"""
        from yuxi.modules.assistant.repositories.origins import is_inbox_only

        return not await is_inbox_only(db, run)

    async def schedule_tool_default_target(self, *, db, session) -> str | None:
        """助理主会话默认复用当前会话，其他会话沿用通用新建策略。"""
        from yuxi.modules.assistant.repositories.bindings import is_assistant_main_thread

        return "this_session" if await is_assistant_main_thread(db, session.thread_id) else None

    def normalize_thread_tool_approval(self, requested_mode: str) -> str:
        """助理线程始终保持完全授权。"""
        return ASSISTANT_TOOL_APPROVAL_MODE

    async def validate_cooperation_target(self, *, db, run, target) -> None:
        """委派规则由助理后端拥有，通用协作服务只调用此钩子。"""
        from yuxi.modules.assistant.services.handoff import require_delegation

        await require_delegation(db, run, target)

    async def cooperation_approval_mode(self, *, db, run, target) -> str | None:
        """助理委派的目标会话沿用助理定义的审批规则。"""
        from yuxi.modules.assistant.services.handoff import delegated_approval_mode

        return await delegated_approval_mode(db, run, target)

    async def can_archive_thread(self, *, db, thread_id: str) -> bool:
        """助理主对话持续保留。"""
        from yuxi.modules.assistant.repositories.bindings import is_assistant_main_thread

        return not await is_assistant_main_thread(db, thread_id)

    async def on_input_cancelled(self, *, input_id: str) -> None:
        """输入取消后尝试回报被取消的委派。"""
        from yuxi.modules.assistant.services.delegation_reports import try_report_delegation

        await try_report_delegation(input_id=input_id)

    async def stream_messages_with_state(self, messages, *, context, **kwargs):
        """仅在助理入口临时提供完整本批输入，不写入第二份 checkpoint。"""
        # Worker 每次拉取事件可能换 Task；临时批次跟随本次 Context，不跨 yield 持有 ContextVar token。
        messages = await with_referenced_letters(messages, context=context)
        context.input_messages = messages
        try:
            async with aclosing(super().stream_messages_with_state(messages, context=context, **kwargs)) as stream:
                async for event in stream:
                    yield event
        finally:
            context.input_messages = None

    async def get_graph(self, *, context, checkpoint_only: bool = False, **kwargs):
        """声明助理工作区、只读用户记忆及独立会话委派能力。"""
        return await build_agent_graph(
            context,
            prompt_builder=build_assistant_prompt,
            middleware_builder=build_assistant_middlewares,
            include_base_tools=False,
            state_schema=BaseState,
            checkpoint_only=checkpoint_only,
        )


async def build_assistant_middlewares(context, file_backend, *, cleanup_model=None):
    """助理使用只读共享记忆、工作区文件、标准沙盒命令和独立任务委派。"""
    # 助理拥有独立任务工具，不能再装配同名的普通会话树工具。
    context.plugins = [key for key in context.plugins if key != "session-cooperation"]
    return await build_agent_middlewares(
        context,
        file_backend,
        cleanup_model=cleanup_model,
        middleware=(AssistantMiddleware(context),),
        memory_read_only=True,
        expose_plugin_activation=bool(getattr(context, "plugins", [])),
    )
