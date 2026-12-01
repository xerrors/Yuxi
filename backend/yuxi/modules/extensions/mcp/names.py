"""远端工具在模型目录中的稳定身份。"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TypedDict

from langchain_core.tools import BaseTool


class MCPToolIdentity(TypedDict):
    """检查点仅保存协议身份，执行对象与凭据留在所属 Run。"""

    server: str
    raw_name: str
    revision: str


@dataclass(frozen=True, slots=True)
class MCPToolCatalog:
    """保存发现时的连接修订及与该连接绑定的原始工具。"""

    revision: str
    tools: list[BaseTool]


@dataclass(frozen=True, slots=True)
class MCPToolSource:
    """把已登记的模型工具绑定到原始协议身份与当前 Run 的执行对象。"""

    server: str
    raw_name: str
    tool: BaseTool
    revision: str

    @property
    def identity(self) -> MCPToolIdentity:
        """提取可持久化并跨 Run 核对的协议身份。"""
        return {"server": self.server, "raw_name": self.raw_name, "revision": self.revision}


def external_tool_name(slug: str, raw_name: str) -> str:
    """生成模型可用的名称，歧义、超长或特殊字符使用独立摘要空间。"""
    name = f"mcp__{slug}__{raw_name}"
    if (
        len(name) <= 64
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slug)
        and "__" not in slug
        and not slug.endswith("_")
        and re.fullmatch(r"[A-Za-z0-9_-]+", raw_name)
    ):
        return name
    identity = json.dumps([slug, raw_name], ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return "mcp___" + hashlib.sha256(identity).hexdigest()[:24]
