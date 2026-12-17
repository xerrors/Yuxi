# 开发插件

插件把说明、专属工具和调用逻辑放在一个目录里，随 Yuxi 部署发布。插件类继承 `YuxiPlugin`，智能体选择插件后，平台为它创建独立的 `PluginMiddleware` 适配器；工具调用数据库或外部服务时，仍要在执行处检查用户权限。

只有操作说明用普通 Skill；说明加专属工具、专属 MCP 或每轮调用逻辑用插件；页面、后台作业或其他进程也要用的逻辑放业务模块，由插件调用。

## 1. 创建插件目录

在 `backend/yuxi/modules/extensions/plugins/text_metrics/` 下放 `plugin.py` 和 `skills/text-metrics/SKILL.md`。`skills/` 下只能有一个顶层目录，目录名必须等于 `entry_skill`，并列的第二个目录会让初始化失败。入口 frontmatter 写 `name` 和 `description`，解析出的 slug 必须等于目录名，依次取 `slug`、合法的 `name`、展示名；正文写明调用 `count_text_characters` 并向用户说明统计口径。

`load_plugin` 返回的入口路径是相对链接基准；撤销入口读取权会撤下整包投影。

## 2. 实现插件

```python
from langchain_core.tools import tool

from yuxi.modules.extensions.plugins.base import YuxiPlugin


@tool
def count_text_characters(text: str) -> int:
    """统计原文字符数，包含空白与标点。"""
    return len(text)


class TextMetricsPlugin(YuxiPlugin):
    plugin_id = "text-metrics"
    name = "文本统计"
    description = "精确统计文本字符数并解释统计口径。"
    entry_skill = "text-metrics"
    skills = ("text-metrics",)
    mcps = ()
    tools = (count_text_characters,)
```

`entry_skill` 必须包含在 `skills` 中，`skills` 和 `mcps` 必须是元组。`on_model_call` 为激活后的每次模型调用补充动态提示，`on_tool_call` 在 `await handler(request)` 前后包装工具调用。平台适配器确认激活后才调用两个钩子，取消、审批中断与执行错误继续向外传播。实例在构图时创建，跨 Run 的事实要落到已有的持久化能力。

## 3. 显式注册

在 `backend/yuxi/modules/extensions/plugins/registry.py` 导入 `TextMetricsPlugin` 并加入 `REGISTERED_PLUGINS`，元组顺序就是装配顺序，包装钩子按此顺序进入调用、按相反顺序退出。`app-init` 校验插件声明、MCP 连接和 Skill 目录；标识为空或重复、专属工具名与平台工具或其他插件重名、引用其他插件的入口 Skill 或专属 MCP，都会让初始化失败，API 和 worker 不会启动。只建目录而不登记，代码和配套说明都不会启用。

## 4. 发布并启用

把代码和配套目录一起部署，经 `app-init` 同步 Skill，再启动同一版本的 API 和 worker；已有 Schema 升级见 [Skills 升级说明](./skills-management.md#从运行依赖升级)。同步阶段遇到重复的 Skill 标识、缺少 `SKILL.md`、入口以外还有并列目录，或与已存在的非内置共享 Skill 同名，都会让初始化失败。

在智能体配置的“插件”中选择“文本统计”并保存，创建新会话：模型看到功能摘要，调用 `load_plugin`（`{"plugin_id": "text-metrics"}`）取得入口说明并记录 `activated_plugins`，下一次请求获得 `count_text_characters`。加载结果、工具调用和最终字符数确认功能生效。插件未出现在候选里时，检查注册、内容同步和入口 Skill 读取权；加载失败时不记录激活，返回内容说明原因。

## 资源如何组织

| 资源 | 开发方式 |
| --- | --- |
| 入口与私有配套内容 | `skills/<entry_skill>/SKILL.md`，私有文件同包并在入口正文引用 |
| 共享辅助 Skill | 在 `skills` 中引用已有标识，如 `chat-widgets` |
| 专属工具 | 插件目录内实现，由 `tools` 声明，名称避开平台工具和其他插件 |
| 专属 MCP | `mcps` 中提供 `BuiltinMCP`，激活插件后才获得对应工具 |
| 共享 MCP | `mcps` 填写可直接选择的服务标识，沿用当前用户的连接与权限 |
| 通用工具 | 由智能体的工具配置选择 |

插件目录只发布一个顶层入口包；并列放置的私有包升级前移入入口目录，并从 `skills` 中移除其独立标识。

## 如何验证

真实图测试见 `backend/test/unit/middlewares/test_plugins_middleware.py`，至少覆盖激活前模型看不到专属工具、撤销访问后已有激活记录无法绕过权限。运行时权限与恢复见 [插件激活与恢复](../mechanisms/agent-runtime.md#插件激活与恢复)。
