"""命令工具保留沙盒返回的退出码和输出截断信息。"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.sandbox import backend


@pytest.mark.asyncio
async def test_execute_reports_failed_command_and_truncated_output(monkeypatch):
    """工具调用成功时，命令本身仍可能以非零状态退出。"""
    provider = SimpleNamespace(execute=lambda *args, **kwargs: ("partial output", 7, True))
    monkeypatch.setattr(backend, "get_sandbox_provider", lambda: provider)
    runtime = SimpleNamespace(context=SimpleNamespace(uid="test-user", workdir_relative_path="projects/demo"))
    execute = CommandMiddleware().tools[0]
    result = await execute.ainvoke(
        {"type": "tool_call", "id": "call-1", "name": "execute", "args": {"command": "exit 7", "runtime": runtime}}
    )

    assert result.status == "success"
    assert result.artifact == {"exit_code": 7}
    assert result.content == "partial output\n[Command failed with exit code 7]\n[Output was truncated due to size limits]"


@pytest.mark.asyncio
async def test_execute_rejects_excessive_timeout():
    """超过一小时的命令在调用沙盒前拒绝。"""
    execute = CommandMiddleware().tools[0]
    with pytest.raises(ValidationError, match="less than or equal to 3600"):
        await execute.ainvoke({"command": "pwd", "timeout": 3601})
