"""主会话 Steer Middleware。"""

from langchain.agents.middleware import AgentMiddleware, hook_config


class SteerMiddleware(AgentMiddleware):
    """在安全生命周期边界结束当前 Run，让队列优先执行 Steer。"""

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        """工具结果补齐后写入本段用户消息，再检查后续引导。"""
        update = {}
        if suspended_input := state.get("resume_user_input"):
            run_id, messages = suspended_input
            update["resume_user_input"] = None
            if run_id == runtime.context.run_id:
                update["messages"] = messages
        jump = await self._jump_if_steer_requested(runtime)
        if jump is not None:
            runtime.context.steer_before_model = True
            update.update(jump)
        return update or None

    @hook_config(can_jump_to=["end"])
    async def aafter_model(self, state, runtime):
        """兜底处理无工具模型轮次，避免 Steer 落在最后一次检查之后。"""
        if _last_message_has_tool_calls(state):
            return None
        return await self._jump_if_steer_requested(runtime)

    async def _jump_if_steer_requested(self, runtime):
        """在模型调用边界读取持久待接管事实。"""
        from yuxi.modules.agents.services.runs import should_yield_for_steer

        run_id = getattr(runtime.context, "run_id", None)
        if not run_id or not await should_yield_for_steer(run_id):
            return None
        return {"jump_to": "end"}


def _last_message_has_tool_calls(state) -> bool:
    """判断模型最后一条消息是否仍需执行工具，避免跳过工具批次。"""
    messages = state.get("messages") if isinstance(state, dict) else None
    if not messages:
        return False
    last_message = messages[-1]
    if isinstance(last_message, dict):
        return bool(last_message.get("tool_calls"))
    return bool(getattr(last_message, "tool_calls", None))
