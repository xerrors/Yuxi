"""部署代码注册适配器，拒绝用户指定任意模块或接口地址。"""

from typing import Literal

from yuxi.modules.channels.base import ChannelAdapter
from yuxi.modules.channels.feishu import Feishu
from yuxi.shared.errors import InvalidInputError

DeliveryChannel = Literal["web", "feishu"]

_adapters: dict[str, ChannelAdapter] = {Feishu.key: Feishu()}


def adapter_for(provider: str) -> ChannelAdapter:
    """查找允许接入的渠道。"""
    if provider not in _adapters:
        raise InvalidInputError("不支持该消息渠道")
    return _adapters[provider]


def channel_name(provider: str) -> str | None:
    """按部署注册表展示来源名称，不把名称当作授权凭据。"""
    adapter = _adapters.get(provider)
    return adapter.name if adapter else None


def is_delivery_channel(value: object) -> bool:
    """网页为本地投影，其余可选去向必须来自部署注册表。"""
    return isinstance(value, str) and (value == "web" or value in _adapters)
