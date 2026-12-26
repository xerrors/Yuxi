"""助理独立委派的工具边界与可选交接参数。"""

import pytest

from yuxi.modules.assistant.runtime.tasks import create_assistant_task_tools

pytestmark = pytest.mark.unit


def test_independent_tasks_expose_only_nonblocking_cooperation_tools():
    """独立任务使用同一协作入口，但不暴露树创建参数、持久等待或用户沟通。"""
    tools = {tool.name: tool for tool in create_assistant_task_tools()}
    assert set(tools) == {"create_session", "submit_input", "send_message", "cancel_turn", "list_sessions", "list_agents", "get_result"}
    schema = tools["create_session"].tool_call_schema.model_json_schema()
    assert set(schema["properties"]) == {"name", "description", "agent_id", "report_policy", "report_channel", "handoff"}
    assert set(schema["required"]) == {"name", "description"}
    assert schema["properties"]["agent_id"]["default"] is None
    assert schema["properties"]["report_policy"]["default"] == "all"
    assert schema["properties"]["report_channel"]["default"] is None
    assert schema["properties"]["handoff"]["default"] is None
    follow_up = tools["submit_input"].tool_call_schema.model_json_schema()
    assert set(follow_up["properties"]) == {"target", "description", "report_policy", "report_channel", "handoff"}
    assert set(follow_up["required"]) == {"target", "description"}
    directory = tools["list_sessions"].tool_call_schema.model_json_schema()
    assert directory["properties"]["scope"]["default"] == "delegated"
