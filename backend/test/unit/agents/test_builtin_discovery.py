"""内置定义发现与失败边界。"""

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_assistant_backend_registration_follows_startup_flag(enabled):
    """关闭助理时通用后端仍可用，装配 API 路由也不加载助理执行图。"""
    source = f"""
import sys
import yuxi.api.routers
from yuxi.modules.agents.runtime.agent_backends import AGENT_BACKENDS

assert "ChatbotAgent" in AGENT_BACKENDS
assert ("Assistant" in AGENT_BACKENDS) == {enabled == "true"}
if "Assistant" not in AGENT_BACKENDS:
    assert "yuxi.modules.assistant.runtime.graph" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", source], env={**os.environ, "YUXI_ASSISTANT_ENABLED": enabled}, check=True)
