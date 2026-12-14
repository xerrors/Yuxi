"""aBridge 设备操作插件。"""

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.extensions.mcp.config import BuiltinMCP
from yuxi.modules.extensions.plugins.abridge.prompt import DEVICE_TOOLS_PROMPT
from yuxi.modules.extensions.plugins.abridge.takeover_tool import request_browser_takeover
from yuxi.modules.extensions.plugins.base import YuxiPlugin
from yuxi.modules.models.messages import append_system_prompt
from yuxi.shared.errors import StateConflictError


class AbridgePlugin(YuxiPlugin):
    """按当前用户设备授权提供设备操作与画面展示说明。"""

    plugin_id = "abridge"
    name = "aBridge 设备"
    description = "操作已授权设备，并在需要登录或人工输入时请求用户接管 Cube 浏览器。"
    entry_skill = "abridge"
    skills = ("abridge", "chat-widgets")
    tools = (request_browser_takeover,)
    requires_all_mcps = False
    mcps = (
        BuiltinMCP(
            slug="abridge",
            manifest={
                "type": "http",
                "url": "http://abridge:8765/mcp",
                "extra_data": {"name": "aBridge", "description": "使用当前用户授权的电脑和浏览器设备。"},
            },
            delegation=lambda **kwargs: _delegation(**kwargs),
            available=lambda db: _available(db),
        ),
    )

    async def on_model_call(self, request, handler):
        """为已激活的设备能力补充沙盒边界与操作恢复约束。"""
        request = request.override(system_message=append_system_prompt(request.system_message, DEVICE_TOOLS_PROMPT.strip()))
        return await handler(request)


async def _available(db) -> bool:
    """当前实例须启用设备委托并拥有有效服务地址。"""
    from yuxi.modules.extensions.plugins.abridge.options import connection_settings

    try:
        return (await connection_settings(db)).configured
    except StateConflictError as exc:
        if exc.code != "abridge_invalid_configuration":
            raise
        logger.warning("component=abridge available=false reason=abridge_invalid_configuration")
        return False


async def _delegation(*, uid, context, management, before_request) -> dict:
    """按当前用户与设备配置装配出站委托。"""
    from yuxi.modules.extensions.plugins.abridge.client import abridge_mcp_connection

    return await abridge_mcp_connection(uid=uid, before_request=before_request, context=context)
