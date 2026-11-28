"""按需向智能体提供个人定时任务管理。"""

from yuxi.modules.extensions.plugins.base import YuxiPlugin
from yuxi.modules.extensions.plugins.schedules.tools import (
    delete_scheduled_task,
    list_recent_scheduled_runs,
    list_scheduled_tasks,
    pause_scheduled_task,
    upsert_scheduled_task,
)


class ScheduledTasksPlugin(YuxiPlugin):
    """组合定时任务工具和入口说明。"""

    plugin_id = "scheduled-tasks"
    name = "定时任务"
    description = "查找和管理当前项目和智能体的定时任务，查询最近运行。"
    entry_skill = "scheduled-tasks"
    skills = (entry_skill,)
    # 经工具显式转换的领域错误可以反馈给模型，未知异常仍由运行时屏蔽。
    tools = tuple(
        item.model_copy(update={"handle_tool_error": True})
        for item in (
            list_scheduled_tasks,
            upsert_scheduled_task,
            pause_scheduled_task,
            delete_scheduled_task,
            list_recent_scheduled_runs,
        )
    )
