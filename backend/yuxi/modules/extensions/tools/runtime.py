"""装配当前运行可执行的本地、插件 与 MCP 工具及来源。"""

from typing import Any

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.extensions.mcp.builtin import BUILTIN_MCP_SERVERS, supports_direct_mcp_selection
from yuxi.modules.extensions.mcp.names import MCPToolSource, external_tool_name
from yuxi.modules.extensions.tools.builtin import BASE_TOOL_NAMES
from yuxi.modules.extensions.tools.catalog import get_tool_instances_by_category


async def resolve_configured_runtime_tools(context, *, include_base_tools: bool = True) -> list[Any]:
    """构图前装配工具并记录授权检查使用的真实来源。"""
    from yuxi.modules.extensions.mcp.service import resolve_runtime_mcp_tools

    context.mcp_tool_sources = {}
    context.mcp_tools = {}
    context.registered_builtin_tool_names = set()
    selected_tools = []
    builtin_tools = {tool.name: tool for tool in get_tool_instances_by_category("builtin")}
    from yuxi.modules.extensions.web.services import available_web_tools

    # 工具注册稳定，凭据决定本轮可绑定能力；执行时再次读取有效配置。
    requested_web = {"web_search", "web_fetch"} & set(getattr(context, "tools", None) or [])
    available_web = await available_web_tools() if requested_web else set()
    for name in {"web_search", "web_fetch"} - available_web:
        builtin_tools.pop(name, None)

    base_tools = BASE_TOOL_NAMES if include_base_tools else ()
    for tool_name in (*base_tools, *(getattr(context, "tools", None) or [])):
        if not isinstance(tool_name, str) or tool_name in context.registered_builtin_tool_names:
            continue
        tool = builtin_tools.get(tool_name)
        if tool is None:
            logger.warning(f"Configured builtin tool not found, skip: {tool_name}")
            continue
        selected_tools.append(tool)
        context.registered_builtin_tool_names.add(tool_name)

    loaded = await resolve_runtime_mcp_tools(
        [slug for slug in (getattr(context, "mcps", None) or []) if supports_direct_mcp_selection(slug)],
        uid=getattr(context, "uid", None),
        run_tools=context.mcp_tools,
        unavailable=getattr(context, "mcp_unavailable", None),
        context=context,
    )

    for server_tools in register_mcp_tools(context, loaded).values():
        selected_tools.extend(server_tools)
    return selected_tools


def register_mcp_tools(context, loaded, *, require_all=False):
    """按完整服务目录登记执行对象，显式激活插件时整批成功才发布。"""
    if not loaded:
        return {}
    local_names = set(getattr(context, "registered_builtin_tool_names", None) or ())
    local_names.update(getattr(context, "middleware_tool_names", ()))
    local_names.update(context.plugin_tool_names)

    pending = {}
    registered = {}
    for server, discovered in loaded.items():
        try:
            catalog = _bind_mcp_catalog(server, discovered, local_names, context.mcp_tool_sources, pending)
        except ValueError as exc:
            if require_all:
                raise
            context.mcp_unavailable[server] = str(exc)
            continue
        pending.update(catalog)
        registered[server] = [source.tool for source in catalog.values()]

    # 检查和发布之间没有 await，同一 Run 并行激活不会抢占彼此的来源。
    context.mcp_tool_sources.update(pending)
    return registered


def _bind_mcp_catalog(server, discovered, local_names, registered, pending):
    """校验单个服务并构造模型视图，保留 adapter 已绑定的协议调用。"""
    catalog = {}
    for tool in discovered:
        raw_name = tool.name
        name = raw_name if server in BUILTIN_MCP_SERVERS else external_tool_name(server, raw_name)
        source = pending.get(name) or registered.get(name)
        if name in local_names or name in catalog or (source and (source.server, source.raw_name) != (server, raw_name)):
            raise ValueError(f"连接器 {server} 工具名冲突，请检查连接器目录")
        if source is not None:
            catalog[name] = source
            continue
        if name != raw_name:
            description = tool.description
            if name.startswith("mcp___"):
                description = f"{server} / {raw_name}\n{description}"
            tool = tool.model_copy(update={"name": name, "description": description})
        catalog[name] = MCPToolSource(server, raw_name, tool)
    return catalog
