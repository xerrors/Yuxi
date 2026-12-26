"""唤醒条件与模型消息语义的纯逻辑验证。"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from yuxi.modules.assistant.repositories.outbox import WAKEUP_DELIVERY_KEY
from yuxi.modules.assistant.services.wakeups import observe_wakeup, validate_wakeup, wakeup_message
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import InvalidInputError


@pytest.mark.parametrize("args", [(None, 60), ("", 60), ("target", None), ("target", True), ("target", 59)])
def test_invalid_model_conditions_fail(args):
    """精确任务和超时秒数都必须有效。"""
    with pytest.raises(InvalidInputError):
        validate_wakeup("跟进", "检查结果", *args)


def test_wakeup_tool_requires_a_task_and_timeout():
    """只有普通定时任务接受纯时间计划。"""
    from yuxi.modules.assistant.runtime.wakeups import create_wakeup_tools

    tool = next(tool for tool in create_wakeup_tools() if tool.name == "schedule_wakeup")
    schema = tool.tool_call_schema.model_json_schema()
    assert "at" not in schema["properties"]
    assert {"input_id", "timeout_seconds"} <= set(schema["required"])


def test_observation_prioritizes_terminal_and_preserves_source():
    """终态优先并保留精确失败身份；未到截止时间不误报超时。"""
    now = utc_now()
    row = SimpleNamespace(
        id="wake", kind="input_terminal", due_at=now - timedelta(seconds=1), reason="跟进", instruction="核验", condition_data={}
    )
    target = {
        "terminal": True,
        "session_id": "task",
        "input_id": "original",
        "status": "failed",
        "turn_id": "exact",
        "result_run_id": "final",
    }
    result = observe_wakeup(row, target, now)
    assert result["trigger"] == "task_terminal" and result["result_run_id"] == "final"
    assert "不表示用户发送了新请求" in wakeup_message(row, result)
    assert "省略 channel" not in wakeup_message(row, result)
    row.condition_data[WAKEUP_DELIVERY_KEY] = {"channel": "feishu", "binding_id": "private-binding"}
    message = wakeup_message(row, result)
    assert "省略 channel" in message and "private-binding" not in message
    target["terminal"] = False
    assert observe_wakeup(row, target, now)["trigger"] == "timeout"
    row.due_at = now + timedelta(seconds=1)
    assert observe_wakeup(row, target, now) is None
