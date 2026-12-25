"""执行后端的计划任务扩展点。"""

from yuxi.modules.agents.runtime.base import BaseAgent


class MinimalAgent(BaseAgent):
    """只用于验证基础后端默认策略的最小实现。"""

    async def get_graph(self, *, context, checkpoint_only: bool = False):
        raise NotImplementedError


async def test_base_agent_schedule_hooks_are_neutral():
    """未声明扩展时，计划任务继续使用通用身份和目标。"""
    agent = MinimalAgent()

    assert agent.schedule_tool_api_key_session_condition() is None
    assert await agent.schedule_tool_write_allowed(db=None, run=None)
    assert await agent.schedule_tool_default_target(db=None, session=None) is None
