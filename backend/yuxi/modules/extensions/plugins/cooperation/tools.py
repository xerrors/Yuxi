"""会话协作插件的模型工具。"""

import json
from typing import Annotated, Literal

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.func import task
from langgraph.prebuilt.tool_node import ToolRuntime
from langgraph.types import Command, interrupt
from pydantic import Field, ValidationError

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.extensions.plugins.base import StrictToolInput
from yuxi.shared.errors import InvalidOperationError


@tool
async def create_session(
    title: Annotated[str, Field(min_length=1, max_length=255, description="会话标题，可重名，例如「调研协作机制」。")],
    description: Annotated[str, Field(description="交给新会话的任务说明。")],
    runtime: ToolRuntime,
    agent_id: Annotated[str | None, Field(description="list_agents 返回的 id，省略时继承当前配置与实际模型。")] = None,
    mode: Annotated[Literal["child", "root"], Field(description="child 创建直属子会话；root 创建继承当前项目的独立顶层对话。")] = "child",
) -> dict | ToolMessage:
    """创建会话并派发首项任务，返回 title、thread_id 和 input_id。沿用当前项目、工作目录和审批模式。"""
    try:
        return await _invoke(
            runtime,
            "create_session",
            title=title,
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
async def send_message(
    thread_id: Annotated[str, Field(min_length=1, description="同用户、同 APP 的目标会话 ID。")],
    content: Annotated[str, Field(min_length=1, max_length=100000, description="交给目标会话处理的消息。")],
    runtime: ToolRuntime,
    mode: Annotated[Literal["steer", "follow_up"], Field(description="steer 引导当前轮或唤醒 wait，follow_up 排队派发。")] = "steer",
) -> dict:
    """发送消息，返回 thread_id 和 input_id。空闲会话可开启新轮，等待审批或回答的会话拒收。"""
    return await _invoke(runtime, "send_message", thread_id=thread_id, content=content, mode=mode, call_id=runtime.tool_call_id)


@tool
async def cancel_turn(thread_id: str, turn_id: str, runtime: ToolRuntime) -> dict:
    """取消目标 Session 的精确 Turn，保留历史和已产生副作用。"""
    return await _invoke(runtime, "cancel_turn", thread_id=thread_id, turn_id=turn_id, call_id=runtime.tool_call_id)


@tool
async def list_sessions(
    runtime: ToolRuntime,
    scope: Annotated[
        Literal["project", "all"], Field(description="project 查询当前项目；all 分页查询当前用户与 APP 的历史会话。")
    ] = "project",
    offset: Annotated[int, Field(ge=0, description="仅 scope=all 时生效，每页最多 10 条。")] = 0,
) -> dict:
    """列出会话、轮次进度与等待类型，省略答复正文。"""
    return await _invoke(runtime, "list_sessions", scope=scope, offset=offset)


@tool
async def list_agents(runtime: ToolRuntime) -> dict:
    """列出当前执行用户可调用的 Agent 配置，只返回 id、name 和 description。"""
    return await _invoke(runtime, "list_agents")


class WaitInput(StrictToolInput):
    """拒绝未知参数，避免将指定会话的等待误当成无参等待。"""

    thread_id: str | None = Field(default=None, min_length=1, description="目标会话 ID。省略时等待本轮派发。")
    timeout_seconds: int = Field(default=300, ge=1, le=1800, description="本次等待的最长秒数。")


@tool(args_schema=WaitInput)
async def wait(
    runtime: ToolRuntime,
    thread_id: str | None = None,
    timeout_seconds: int = 300,
) -> dict | ToolMessage | Command:
    """等待任务结果并释放执行名额。无参时收取本轮派发中尚未报告的结果，每批只调用一次。
    指定目标时只等调用时的活动轮次。任一任务结束返回 results_ready，无任务返回 nothing_to_wait_for。
    用户引导、会话引导和超时分别返回 user_message、session_message 和 timeout，引导正文随对话送达。
    results 包含任务状态、已完成的答复和失败信息。
    """
    if thread_id is None and _duplicate_default_wait(runtime):
        return ToolMessage(content="同一批工具调用只需一次 wait()。", name="wait", tool_call_id=runtime.tool_call_id, status="error")

    turn_id = runtime.context.turn_id
    reported = runtime.state.get("reported_cooperation_results")
    reported_result_keys = reported["result_keys"] if reported and reported["turn_id"] == turn_id else []

    @task
    async def prepare_wait():
        """冻结等待目标和截止时间，恢复时复用首次读取。"""
        return await _invoke(
            runtime,
            "wait",
            thread_id=thread_id,
            reported_result_keys=reported_result_keys,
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
    for call in calls:
        if call["id"] == runtime.tool_call_id:
            break
        if call["name"] != "wait":
            continue
        try:
            args = WaitInput.model_validate(call["args"])
        except ValidationError:
            # 参数错误由该调用自行报告，不能占用本批的默认等待。
            continue
        if args.thread_id is None:
            return True
    return False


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
