"""助理的独立任务工具，通过主线会话协作服务派发。"""

from typing import Annotated, Literal

from langchain_core.tools import StructuredTool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.assistant.models.wakeups import DelegationReportPolicy
from yuxi.modules.assistant.services.delegation_reports import DelegationOptions
from yuxi.modules.assistant.services.handoff import AssistantHandoff
from yuxi.modules.channels.registry import DeliveryChannel

ReportPolicy = Annotated[
    DelegationReportPolicy,
    Field(description="all 回报完成、失败、取消和人工等待；exceptions 仅回报失败、取消和人工等待；silent 不登记自动回报。"),
]


def create_assistant_task_tools() -> list[StructuredTool]:
    """助理直接委派独立任务，普通会话的树协作由插件提供。"""

    async def create_task(
        name: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")],
        description: str,
        runtime: ToolRuntime,
        agent_id: str | None = None,
        report_policy: ReportPolicy = "all",
        handoff: AssistantHandoff | None = None,
        report_channel: DeliveryChannel | None = None,
    ) -> dict:
        """创建未选择项目的独立根会话，不继承当前对话和工作目录。省略 agent_id 时使用普通智能助手。

        description 写明用户原始要求、约束、必要背景、可访问的资料位置、交付物和完成标准。
        用回执中的 input_id 跟踪实际任务。默认自动回报，另约时间检查用 upsert_scheduled_task。
        仅当本人直接明确指定回报渠道时填 report_channel，省略沿来源。
        请执行者给出可访问的交付物引用、完成范围和实际验证证据。
        可用 handoff 指定要交接的主对话原话、事项、明确授权的文件和验收条件。
        """
        return await _invoke_cooperation(
            runtime,
            "create_task",
            name=name,
            description=description,
            agent_id=agent_id,
            call_id=runtime.tool_call_id,
            delegation=DelegationOptions(report_policy=report_policy, handoff=handoff, report_channel=report_channel),
        )

    async def submit_input(
        target: str,
        description: str,
        runtime: ToolRuntime,
        report_policy: ReportPolicy = "all",
        handoff: AssistantHandoff | None = None,
        report_channel: DeliveryChannel | None = None,
    ) -> dict:
        """向当前用户与 APP 的 Session 提交新工作，忙碌时排队，等待用户时拒绝。

        本次输入有独立自动回报。接续或补验时写清原任务、要核验或补齐的内容、授权范围和证据要求。
        用 handoff 交接更正时，须指定与 target 对应的原委派 prior_input_id。
        仅当本人直接明确指定回报渠道时填 report_channel，省略沿来源。
        """
        return await _invoke_cooperation(
            runtime,
            "send_message",
            thread_id=target,
            content=description,
            mode="follow_up",
            call_id=runtime.tool_call_id,
            delegation=DelegationOptions(report_policy=report_policy, handoff=handoff, report_channel=report_channel),
        )

    async def send_message(target: str, content: str, runtime: ToolRuntime) -> dict:
        """向当前用户与 APP 的 Session 发送引导，空闲时启动会话。"""
        return await _invoke_cooperation(runtime, "send_message", thread_id=target, content=content, call_id=runtime.tool_call_id)

    async def cancel_turn(target: str, turn_id: str, runtime: ToolRuntime) -> dict:
        """取消目标 Session 的精确 Turn，保留历史和已产生副作用。"""
        return await _invoke_cooperation(runtime, "cancel_turn", thread_id=target, turn_id=turn_id, call_id=runtime.tool_call_id)

    async def list_sessions(
        runtime: ToolRuntime,
        scope: Annotated[
            Literal["project", "all", "delegated"],
            Field(
                description=(
                    "delegated 跨项目查询本会话直接委派的独立根及同树普通成员。project 仅查当前项目。all 按 offset 分页查询本人历史。"
                )
            ),
        ] = "delegated",
        offset: Annotated[int, Field(ge=0, description="仅 scope=all 时生效的历史偏移，每页最多 10 条。")] = 0,
    ) -> dict:
        """查询会话目录，默认跨项目查直接委派的任务及同树成员。用 thread_id 和 turn_id 核对目标。"""
        return await _invoke_cooperation(runtime, "list_sessions", scope=scope, offset=offset)

    async def list_agents(runtime: ToolRuntime) -> dict:
        """列出当前执行用户可调用的 Agent 配置，只返回 id、name 和 description。"""
        return await _invoke_cooperation(runtime, "list_agents")

    async def get_result(runtime: ToolRuntime, input_id: str | None = None, turn_id: str | None = None) -> dict:
        """读取指定输入或轮次的结果。传原 input_id 或 turn_id，二选一。

        waiting 时查看 waitpoint 中的原问题、选项或审批内容。读取不会回答问题或恢复执行。
        completed 只表示该轮运行完成；核对真实交付物及证据后才能确认满足用户要求。
        """
        return await _invoke_cooperation(runtime, "get_result", input_id=input_id, turn_id=turn_id)

    tools = [StructuredTool.from_function(name="create_session", coroutine=create_task)]
    functions = [submit_input, send_message, cancel_turn, list_sessions, list_agents, get_result]
    tools.extend(StructuredTool.from_function(coroutine=fn) for fn in functions)
    return tools


async def _invoke_cooperation(runtime, operation, **kwargs):
    """复用持久 Run 身份调用协作服务，工具参数不能声明用户。"""
    from yuxi.modules.agents.services.cooperation import SessionCooperationService

    if not runtime.tool_call_id:
        raise ValueError("协作调用缺少 tool_call_id")
    async with pg_manager.get_async_session_context() as db:
        service = SessionCooperationService(
            db,
            run_id=runtime.context.run_id,
            uid=runtime.context.uid,
            worker_id=runtime.context.worker_id,
            config_snapshot=getattr(runtime.context, "_cooperation_config_snapshot", None),
        )
        return await getattr(service, operation)(**kwargs)
