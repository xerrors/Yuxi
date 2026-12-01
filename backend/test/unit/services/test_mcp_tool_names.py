"""模型工具的名称边界与服务级原子登记。"""

import re

import pytest
from langchain_core.tools import StructuredTool

from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.extensions.mcp.names import MCPToolCatalog, external_tool_name
from yuxi.modules.extensions.tools import runtime


def test_external_names_are_stable_disjoint_and_provider_safe():
    """分隔符、字符替换、大小写与截断均不能合并工具。"""
    assert external_tool_name("Team-A", "edit_file") == "mcp__Team-A__edit_file"
    assert external_tool_name("a", "x" * 56) == "mcp__a__" + "x" * 56
    inputs = [
        ("a__b", "c"),
        ("a", "b__c"),
        ("a_", "b"),
        ("a", "_b"),
        ("team", "A.B"),
        ("team", "A-B"),
        ("team", "A_B"),
        ("team", "a_b"),
        ("a", "x" * 57),
        ("a", "x" * 56 + "y"),
        ("team", "查询"),
        ("team", ""),
    ]
    names = [external_tool_name(*identity) for identity in inputs]
    assert len(set(names)) == len(inputs)
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) for name in names)
    assert re.fullmatch(r"mcp___[0-9a-f]{24}", names[0])
    assert names[1] == "mcp__a__b__c"
    assert names[0] == "mcp___528239e9b39f37f52c97c645"


def test_collision_preserves_entire_healthy_catalog_and_repeated_registration(monkeypatch):
    """强制摘要碰撞不会发布半个服务，也不会改变已登记工具对象。"""
    context = BaseContext(mcp_tool_sources={}, registered_builtin_tool_names=set())
    first = StructuredTool.from_function(lambda: "first", name="a.b", description="first")
    other = StructuredTool.from_function(lambda: "other", name="a b", description="other")
    independent = StructuredTool.from_function(lambda: "independent", name="safe", description="ok")
    monkeypatch.setattr(runtime, "external_tool_name", lambda server, raw: "mcp___0123" if raw != "safe" else "safe_name")
    bound = runtime.register_mcp_tools(context, {"one": MCPToolCatalog("one", [first]), "two": MCPToolCatalog("two", [independent, other])})
    assert set(context.mcp_unavailable) == {"two"}
    assert set(bound) == {"one"} and set(context.mcp_tool_sources) == {"mcp___0123"}
    actual = bound["one"][0]
    assert actual.invoke({}) == "first" and first.name == "a.b"
    assert "one / a.b" in actual.description
    assert runtime.register_mcp_tools(context, {"one": MCPToolCatalog("one", [first])})["one"][0] is actual


def test_failed_multi_server_activation_keeps_independent_plugin_available():
    """组合冲突只拒绝本次激活，同一 Run 仍能单独使用其中的服务。"""
    context = BaseContext(mcp_tool_sources={})
    alias = "mcp__team-a__edit_file"
    external = StructuredTool.from_function(lambda: "external", name="edit_file", description="外部编辑")
    builtin = StructuredTool.from_function(lambda: "builtin", name=alias, description="内置服务")
    builtin_catalog = MCPToolCatalog("builtin-revision", [builtin])
    with pytest.raises(ValueError, match="工具名冲突"):
        runtime.register_mcp_tools(
            context, {"team-a": MCPToolCatalog("external-revision", [external]), "deepwiki-official": builtin_catalog}, require_all=True
        )
    assert context.mcp_tool_sources == {}
    assert context.mcp_unavailable == {}
    selected = runtime.register_mcp_tools(context, {"deepwiki-official": builtin_catalog}, require_all=True)
    assert selected["deepwiki-official"][0].invoke({}) == "builtin"
    assert context.mcp_tool_sources[alias].server == "deepwiki-official"
