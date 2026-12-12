from __future__ import annotations

from types import SimpleNamespace

import pytest

from yuxi.modules.agents.runtime.middlewares import memory as memory_middleware

pytestmark = pytest.mark.unit


async def test_disabled_memory_skips_injection_even_with_cooperation(monkeypatch: pytest.MonkeyPatch):
    async def fake_load(_uid: str):
        return None

    monkeypatch.setattr(memory_middleware, "load_memory_prompt", fake_load)

    middleware = await memory_middleware.create_memory_middleware(SimpleNamespace(uid="user-1", plugins=["session-cooperation"]))

    assert middleware is None


@pytest.mark.parametrize("content", ["", "偏好中文"])
async def test_create_memory_middleware_registers_fixed_tool_schema(monkeypatch: pytest.MonkeyPatch, content: str):
    async def fake_load(_uid: str):
        return content

    monkeypatch.setattr(memory_middleware, "load_memory_prompt", fake_load)

    middleware = await memory_middleware.create_memory_middleware(SimpleNamespace(uid="user-1"))

    assert middleware is not None
    assert f"<memory_data>\n{content}\n</memory_data>" in middleware.system_prompt
    assert [tool.name for tool in middleware.tools] == ["remember_memory"]
    remember_schema = middleware.tools[0].tool_call_schema.model_json_schema()
    assert set(remember_schema["properties"]) == {"content", "replaces"}
