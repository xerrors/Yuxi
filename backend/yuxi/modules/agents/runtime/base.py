from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.stream.transformers import CustomTransformer

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.agents.runtime.context import DEFAULT_MAX_EXECUTION_STEPS, BaseContext, resolve_agent_resource_options
from yuxi.modules.agents.services.input_config import prepare_standard_input_payload, resolve_agent_context_snapshot


@dataclass(frozen=True, slots=True)
class GraphExecutionResult:
    """携带同一图已经提交的 checkpoint，不进入公开事件流。"""

    checkpoint: Any
    steer_before_model: bool = False


def _recursion_limit_from_context(context: BaseContext, default: int) -> int:
    value = getattr(context, "max_execution_steps", default)
    return int(value) if isinstance(value, int) and value > 0 else default


class BaseAgent(ABC):
    """
    定义一个基础 Agent 供 各类 graph 继承
    """

    name = "base_agent"
    description = "base_agent"
    system_managed = False
    visible_in_directory = True
    context_schema: type[BaseContext] = BaseContext  # 智能体上下文 schema

    @property
    def module_name(self) -> str:
        """Get the module name of the agent class."""
        return self.__class__.__module__.split(".")[-2]

    async def get_info(
        self,
        include_configurable_items: bool = True,
        user_role: str | None = None,
        db=None,
        user=None,
        agent_id: int | None = None,
    ):
        # metadata 固定在代码中，由各 Agent 的类属性提供
        metadata = self.load_metadata()
        configurable_items = {}
        if include_configurable_items:
            configurable_items = self.context_schema.get_configurable_items(user_role=user_role)
            if db is not None and user is not None:
                resource_fields = {
                    item["kind"]
                    for item in configurable_items.values()
                    if item.get("kind") in self.context_schema.get_resource_fields().values()
                }
                resource_options = await resolve_agent_resource_options(resource_fields, db=db, user=user, agent_id=agent_id)
                for item in configurable_items.values():
                    if item.get("kind") in resource_options:
                        item["options"] = resource_options[item["kind"]]

        # Merge metadata with class attributes, metadata takes precedence
        return {
            "name": getattr(self, "name", "Unknown"),
            "description": getattr(self, "description", "Unknown"),
            "metadata": metadata,
            "configurable_items": configurable_items,
        }

    async def initial_input_snapshot(self, *, db, agent_item, model_spec, tool_approval_mode):
        """创建会话时冻结该后端的通用输入配置。"""
        return await resolve_agent_context_snapshot(
            model_spec=model_spec,
            tool_approval_mode=tool_approval_mode,
            agent_item=agent_item,
            agent_backend=self,
            db=db,
        )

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
        """准备一次输入的配置快照，特殊后端可覆盖此钩子。"""
        return await prepare_standard_input_payload(
            db=db,
            agent_item=agent_item,
            agent_backend=self,
            agent_session=agent_session,
            current=current,
            source=source,
            event_type=event_type,
            model_spec=model_spec,
            tool_approval_mode=tool_approval_mode,
            mcps=mcps,
        )

    async def publish_tool_result(self, *, db, run, message, result) -> None:
        """在公开工具结果提交前执行后端特有的交付登记。"""
        return None

    def prepare_resource_config(self, *, agent_item, config: dict) -> dict:
        """返回资源查询使用的配置，默认沿用会话快照。"""
        return config

    async def update_definition(self, *, db, repository, agent, changes: dict):
        """更新 Agent 定义，特殊后端可追加自己的绑定同步。"""
        return await repository.update_record(agent, **changes)

    async def on_run_interrupted(self, *, run) -> None:
        """处理被中断 Run 的后端专属后续动作。"""
        return None

    async def on_turn_terminal(self, *, turn_id: str) -> None:
        """处理终态 Turn 的后端专属后续动作。"""
        return None

    async def navigation_title(self, *, db, agent_item, member) -> str | None:
        """返回会话导航需要的后端专属标题，普通 Agent 使用会话标题。"""
        return None

    def public_definition_fields(self) -> dict[str, Any]:
        """返回 Agent 定义的后端扩展字段，默认不增加专属字段。"""
        return {}

    async def schedule_job_details(self, *, db, user, agent_item, job) -> dict:
        """返回定时任务列表所需的后端专属摘要字段。"""
        return {}

    def schedule_tool_api_key_session_condition(self):
        """返回该后端允许定时工具使用的 API Key 会话条件。"""
        return None

    async def schedule_tool_write_allowed(self, *, db, run) -> bool:
        """判断当前运行是否可以写入定时任务。"""
        return True

    async def schedule_tool_default_target(self, *, db, session) -> str | None:
        """返回未指定 target 时的后端默认目标。"""
        return None

    def normalize_thread_tool_approval(self, requested_mode: str) -> str:
        """返回线程设置使用的审批模式。"""
        return requested_mode

    async def can_archive_thread(self, *, db, thread_id: str) -> bool:
        """判断后端是否允许归档线程。"""
        return True

    async def on_input_cancelled(self, *, input_id: str) -> None:
        """处理输入取消后的后端专属后续动作。"""
        return None

    async def validate_cooperation_target(self, *, db, run, target) -> None:
        """核对来源后端是否允许向目标 Agent 委派。"""
        return None

    async def cooperation_approval_mode(self, *, db, run, target) -> str | None:
        """返回来源后端创建协作会话时使用的审批模式。"""
        return None

    async def _stream_input_with_state(
        self,
        graph_input,
        *,
        context: BaseContext,
        callbacks=None,
        metadata=None,
        tags=None,
        run_name=None,
        on_prepared=None,
    ):
        """执行首次输入或人工恢复，携带同一图的最终 checkpoint。"""
        graph = await self.get_graph(context=context)
        config: RunnableConfig = {
            "configurable": {"thread_id": context.thread_id, "uid": context.uid},
            "recursion_limit": _recursion_limit_from_context(context, DEFAULT_MAX_EXECUTION_STEPS),
        }

        if callbacks:
            config["callbacks"] = list(callbacks)
        if metadata:
            graph_metadata = dict(metadata)
            # LangGraph 的 run_id 用于图流重连，业务身份不能占用该保留字段。
            if "run_id" in graph_metadata:
                graph_metadata["yuxi_run_id"] = graph_metadata.pop("run_id")
            config["metadata"] = graph_metadata
        if tags:
            config["tags"] = list(tags)
        if run_name:
            config["run_name"] = run_name

        context.steer_before_model = False
        logger.debug(f"stream_with_state: {context=}")
        async with await graph.astream_events(
            graph_input,
            context=context,
            config=config,
            version="v3",
            transformers=[CustomTransformer],
        ) as run:
            if on_prepared:
                await on_prepared()
            async for event in run:
                method, params = event["method"], event["params"]
                if method == "tools" and params["data"].get("event") in {"tool-finished", "tool-error"}:
                    # 执行图须装配最外层 Guard：保留真实开始和进度，由 Guard 发布最终结局。
                    continue
                payload = params.get("data")
                if method == "custom" and isinstance(payload, dict) and payload.get("type") == "yuxi.tool_lifecycle":
                    event = {**event, "method": "tools", "params": {**params, "data": payload["data"]}}
                yield event

        yield GraphExecutionResult(checkpoint=await graph.aget_state(config), steer_before_model=context.steer_before_model)

    async def stream_messages_with_state(self, messages: list[str], *, context: BaseContext, **kwargs):
        graph_input = {"messages": messages}
        async with aclosing(self._stream_input_with_state(graph_input, context=context, **kwargs)) as stream:
            async for event in stream:
                yield event

    async def stream_resume_with_state(self, resume_input, *, context: BaseContext, **kwargs):
        async with aclosing(self._stream_input_with_state(resume_input, context=context, **kwargs)) as stream:
            async for event in stream:
                yield event

    @abstractmethod
    async def get_graph(self, *, context: BaseContext, checkpoint_only: bool = False) -> CompiledStateGraph:
        """
        获取并编译对话图实例。
        必须确保在编译时设置 checkpointer，否则将无法获取历史记录。
        例如: graph = workflow.compile(checkpointer=checkpointer)
        """
        pass

    def load_metadata(self) -> dict:
        """Load metadata from agent class attribute."""
        metadata = getattr(self, "metadata", {})
        if isinstance(metadata, dict):
            return metadata
        logger.warning(f"Agent {self.module_name} metadata is not a dict, fallback to empty metadata")
        return {}
