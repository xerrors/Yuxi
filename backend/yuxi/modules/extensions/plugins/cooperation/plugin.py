"""按需向智能体提供会话协作工具。"""

import json

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.extensions.plugins.base import YuxiPlugin
from yuxi.modules.extensions.plugins.cooperation.tools import (
    cancel_turn,
    create_session,
    list_agents,
    list_sessions,
    send_message,
    wait,
)
from yuxi.modules.models.messages import append_system_prompt
from yuxi.modules.system.options import system_options


class SessionCooperationPlugin(YuxiPlugin):
    """提供协作工具、操作说明和当前会话身份。"""

    plugin_id = "session-cooperation"
    name = "会话协作"
    description = "创建协作会话、派发任务并等待结果。用户提及 @agent:<id> 并要求分工时，调用 load_plugin 加载本插件。"
    entry_skill = plugin_id
    skills = (entry_skill,)
    tools = (create_session, send_message, cancel_turn, list_sessions, list_agents, wait)

    def __init__(self):
        """在本次构图中缓存所属 Run 的协作身份。"""
        self._identity_run_id = None
        self._identity_prompt = None

    async def on_model_call(self, request, handler):
        """补充当前会话身份，当前 Run 内的模型请求复用该提示。"""
        from yuxi.modules.agents.services.cooperation import SessionCooperationService, session_identity

        context = request.runtime.context
        if self._identity_run_id != context.run_id:
            async with pg_manager.get_async_session_context() as db:
                service = SessionCooperationService(db, run_id=context.run_id, uid=context.uid, worker_id=context.worker_id)
                _, caller = await service.caller()
                identity = {
                    **session_identity(caller),
                    "tree_execution_slots": (await system_options.get(db))["max_cooperation_concurrency"],
                }
            self._identity_prompt = "## 当前协作身份（运行时提供）\n" + json.dumps(identity, ensure_ascii=False)
            self._identity_run_id = context.run_id
        return await handler(request.override(system_message=append_system_prompt(request.system_message, self._identity_prompt)))
