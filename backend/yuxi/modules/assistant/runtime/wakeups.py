"""Assistant 的后续唤醒工具装配。"""

from typing import Annotated, Literal

from langchain_core.tools import StructuredTool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.channels.registry import DeliveryChannel


def create_wakeup_tools() -> list[StructuredTool]:
    """工具只接受预约条件，当前执行上下文提供身份与接收会话。"""
    from yuxi.modules.assistant.services.wakeups import (
        MAX_DAILY_AUTONOMOUS_WAKEUPS,
        MAX_PENDING_AUTONOMOUS_WAKEUPS,
        MIN_WAKEUP_DELAY_SECONDS,
        SessionWakeupService,
    )

    async def schedule_wakeup(
        reason: Annotated[str, Field(min_length=1, max_length=500)],
        instruction: Annotated[str, Field(min_length=1, max_length=2000)],
        runtime: ToolRuntime,
        input_id: Annotated[str, Field(min_length=1, max_length=64)],
        timeout_seconds: Annotated[int, Field(ge=MIN_WAKEUP_DELAY_SECONDS, strict=True)],
        channel: DeliveryChannel | None = None,
    ) -> dict:
        """登记预约后立即返回，不挂起当前工作。"""
        async with pg_manager.get_async_session_context() as db:
            service = SessionWakeupService(db, run_id=runtime.context.run_id, uid=runtime.context.uid, worker_id=runtime.context.worker_id)
            return await service.schedule(
                reason=reason,
                instruction=instruction,
                call_id=runtime.tool_call_id,
                input_id=input_id,
                timeout_seconds=timeout_seconds,
                channel=channel,
            )

    async def list_wakeups(runtime: ToolRuntime) -> dict:
        """查看已登记的唤醒及实际输入和执行状态。"""
        async with pg_manager.get_async_session_context() as db:
            return await SessionWakeupService(
                db, run_id=runtime.context.run_id, uid=runtime.context.uid, worker_id=runtime.context.worker_id
            ).list()

    async def watch_github(
        task_id: Annotated[str, Field(min_length=1, max_length=64)],
        ref: Annotated[str, Field(min_length=1, max_length=180)],
        when: Literal["terminal", "closed", "merged"],
        instruction: Annotated[str, Field(min_length=1, max_length=2000)],
        runtime: ToolRuntime,
    ) -> dict:
        """登记用户明确委托的 GitHub 跟进，条件满足后唤醒一次。"""
        async with pg_manager.get_async_session_context() as db:
            service = SessionWakeupService(db, run_id=runtime.context.run_id, uid=runtime.context.uid, worker_id=runtime.context.worker_id)
            return await service.watch_github(task_id=task_id, ref=ref, when=when, instruction=instruction, call_id=runtime.tool_call_id)

    async def cancel_wakeup(wakeup_id: str, runtime: ToolRuntime) -> dict:
        """取消预约或委派回执中的自动回报，撤回其未消费输入。被关注任务沿用独立取消入口。"""
        async with pg_manager.get_async_session_context() as db:
            return await SessionWakeupService(
                db, run_id=runtime.context.run_id, uid=runtime.context.uid, worker_id=runtime.context.worker_id
            ).cancel(wakeup_id=wakeup_id)

    return [
        StructuredTool.from_function(
            coroutine=schedule_wakeup,
            description=(
                "登记一次自主跟进，立即返回。reason 说明跟进原因，instruction 写明唤醒后要核对什么、如何继续。\n"
                "必须指定精确 input_id 和 timeout_seconds。任务结束或等待超时只唤醒一次。已有委派回报时无需重复登记。\n"
                "只等时间时用 upsert_scheduled_task 的 at 和 target=this_session。仅本人直接明确指定交付渠道时填 channel，省略沿来源。\n"
                f"每主会话最多 {MAX_PENDING_AUTONOMOUS_WAKEUPS} 条待处理自主预约，滚动24小时内最多新建 {MAX_DAILY_AUTONOMOUS_WAKEUPS} 条；"
                f"超时至少 {MIN_WAKEUP_DELAY_SECONDS} 秒。"
            ),
        ),
        StructuredTool.from_function(
            coroutine=watch_github,
            description=(
                "仅当用户在本次对话明确委托主动跟进时登记。先创建未结事项并在 refs 写入该 github:owner/repo#编号。"
                "terminal 匹配关闭或合并，closed 匹配 Issue 关闭或 PR 未合并关闭，merged 仅匹配 PR 合并。"
                "状态满足条件后只唤醒一次，暂不可用会重试。保留回执的 wakeup_id 供查询或取消。"
            ),
        ),
        StructuredTool.from_function(coroutine=list_wakeups),
        StructuredTool.from_function(coroutine=cancel_wakeup),
    ]
