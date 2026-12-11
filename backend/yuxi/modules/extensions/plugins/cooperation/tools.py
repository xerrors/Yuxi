"""会话协作插件的模型工具。"""

import json
from typing import Annotated, Literal

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.func import task
from langgraph.prebuilt.tool_node import ToolRuntime
from langgraph.types import Command, interrupt
from pydantic import Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.shared.errors import InvalidOperationError


@tool
async def create_session(
    name: Annotated[
        str,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z0-9_-]+$",
            description="新会话的局部名称，例如 aaa；只填名称，不填路径或父节点。",
        ),
    ],
    description: str,
    runtime: ToolRuntime,
    agent_id: Annotated[str | None, Field(description="list_agents 返回的配置 id（slug）；省略时继承当前配置。")] = None,
    mode: Annotated[Literal["child", "root"], Field(description="child 创建直属子会话；root 创建继承当前项目的独立顶层对话。")] = "child",
) -> dict | ToolMessage:
    """创建会话并提交初始工作。

    mode=child（默认）创建直属子会话，mode=root 创建继承当前项目的独立顶层对话。
    name 只填局部名称。可指定 list_agents 返回的 agent_id 使用目标配置和模型。
    项目、工作目录和审批模式沿用派发方。
    """
    try:
        return await _invoke(
            runtime,
            "create_session",
            name=name,
            description=description,
            agent_id=agent_id,
            mode=mode,
            call_id=runtime.tool_call_id,
        )
    except InvalidOperationError as exc:
        if exc.code != "cooperation_depth_exceeded":
            raise
        return ToolMessage(content=exc.message, name="create_session", tool_call_id=runtime.tool_call_id, status="error")


@tool
async def submit_input(target: str, description: str, runtime: ToolRuntime) -> dict:
    """向当前用户与 APP 的 Session 提交新工作，忙碌时排队，等待用户时拒绝。"""
    return await _invoke(runtime, "submit_input", target=target, description=description, call_id=runtime.tool_call_id)


@tool
async def send_message(target: str, content: str, runtime: ToolRuntime) -> dict:
    """给当前用户与 APP 下的会话发消息。对方正在调用 wait 时会提前返回。空闲会话会在下次运行时收取消息。"""
    return await _invoke(runtime, "send_message", target=target, content=content, call_id=runtime.tool_call_id)


@tool
async def cancel_turn(target: str, turn_id: str, runtime: ToolRuntime) -> dict:
    """取消目标 Session 的精确 Turn，保留历史和已产生副作用。"""
    return await _invoke(runtime, "cancel_turn", target=target, turn_id=turn_id, call_id=runtime.tool_call_id)


@tool
async def list_sessions(
    runtime: ToolRuntime,
    scope: Annotated[
        Literal["project", "all"], Field(description="project 查询当前项目；all 分页查询当前用户与 APP 的历史会话。")
    ] = "project",
    offset: Annotated[int, Field(ge=0, description="仅 scope=all 时生效的历史偏移，每页最多 10 条。")] = 0,
) -> dict:
    """默认读取当前项目的全部会话；显式 scope=all 查看历史，每页最多 10 条，支持 offset。返回精简进度，不包含结果正文。"""
    return await _invoke(runtime, "list_sessions", scope=scope, offset=offset)


@tool
async def list_agents(runtime: ToolRuntime) -> dict:
    """列出当前执行用户可调用的 Agent 配置，只返回 id、name 和 description。"""
    return await _invoke(runtime, "list_agents")


@tool
async def get_result(runtime: ToolRuntime, input_id: str | None = None, turn_id: str | None = None) -> dict:
    """按 input_id 或 turn_id 读取精确结果，二选一；下一轮不会覆盖结果。"""
    return await _invoke(runtime, "get_result", input_id=input_id, turn_id=turn_id)


@tool
async def wait(
    runtime: ToolRuntime,
    target: Annotated[str | None, Field(min_length=1, description="目标会话的稳定 ID 或当前树内路径。省略时等待本轮派发。")] = None,
    timeout_seconds: Annotated[int, Field(ge=1, le=1800, description="本次等待的最长秒数。")] = 300,
) -> dict | ToolMessage | Command:
    """等待协作结果，等待期间释放执行名额。

    wait() 收取本轮派给其他会话的任务。任一任务结束便可返回，已报告的结果会略过。没有待收任务时返回 nothing_to_wait_for。
    同一批只需一次无参等待。wait(target=...) 固定目标会话此刻的活动轮次，目标空闲时返回 nothing_to_wait_for。
    结果就绪时 reason 为 results_ready。用户向你补充要求或其他会话向你发消息时提前返回 user_message 或 session_message，
    正文随对话送达。排队的后续任务不会打断等待。超时返回 timeout。每次返回的 results 都列出对应任务的当前状态和已有结果。
    """
    if target is None and _duplicate_default_wait(runtime):
        return ToolMessage(content="同一批工具调用只需一次 wait()。", name="wait", tool_call_id=runtime.tool_call_id, status="error")

    turn_id = runtime.context.turn_id
    reported = runtime.state.get("reported_cooperation_results")
    reported_result_keys = reported["result_keys"] if reported and reported["turn_id"] == turn_id else []

    @task
    async def prepare_wait():
        """冻结等待目标、游标和截止时间，恢复时复用首次读取。"""
        return await _invoke(
            runtime,
            "wait",
            target=target,
            reported_result_keys=reported_result_keys,
            after_cursor=runtime.state.get("cooperation_cursor", 0),
            timeout_seconds=timeout_seconds,
        )

    result = await prepare_wait()
    if result.get("kind") == "cooperation":
        result = interrupt(result)

    # 同一目标 Turn 可以消费多个 Input。排队时取消的 Input 没有 Turn。
    terminal_keys = dict.fromkeys(
        f"turn:{item['turn_id']}" if item["turn_id"] else f"input:{item['input_id']}" for item in result["results"] if item["terminal"]
    )
    if not terminal_keys:
        return result
    # 工具完成和已报告集合一起写入图状态，队列投递失败不能导致跳过结果。
    return Command(
        update={
            "messages": [ToolMessage(content=json.dumps(result, ensure_ascii=False), name="wait", tool_call_id=runtime.tool_call_id)],
            "reported_cooperation_results": {"turn_id": turn_id, "result_keys": list(terminal_keys)},
        }
    )


def _duplicate_default_wait(runtime: ToolRuntime) -> bool:
    """同一模型工具批的无参等待共用结果来源，只接受第一项。"""
    calls = next((message.tool_calls for message in reversed(runtime.state["messages"]) if isinstance(message, AIMessage)), [])
    first = next((call for call in calls if call["name"] == "wait" and call["args"].get("target") is None), None)
    return first is not None and first["id"] != runtime.tool_call_id


async def _invoke(runtime: ToolRuntime, operation: str, **kwargs):
    """按当前 Run 的持久身份调用协作服务。"""
    from yuxi.modules.agents.services.cooperation import SessionCooperationService

    if not runtime.tool_call_id:
        raise ValueError("协作调用缺少 tool_call_id")
    async with pg_manager.get_async_session_context() as db:
        service = SessionCooperationService(
            db,
            run_id=runtime.context.run_id,
            uid=runtime.context.uid,
            worker_id=runtime.context.worker_id,
            config_snapshot=runtime.context._cooperation_config_snapshot,
        )
        return await getattr(service, operation)(**kwargs)
