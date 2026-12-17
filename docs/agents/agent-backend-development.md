# 开发智能体后端

本页只讲 Agent 后端的代码装配。配置字段和权限见[配置智能体](./agents-config.md)，运行期上下文见 [Agent 运行时上下文](../mechanisms/agent-runtime.md)。

## 先选扩展方式

| 需求 | 做法 | 位置 |
| --- | --- | --- |
| 只换提示词、模型、Skill、插件或连接器的选择，执行图不变 | 新增预置角色 | `backend/yuxi/modules/agents/presets/` |
| 需要新的执行图、状态、Context 字段或流式行为 | 新增执行后端 | `backend/yuxi/modules/agents/runtime/agent_backends/<your_agent>/` |

预置角色不改任何注册表；执行后端必须在 `AGENT_BACKENDS` 里显式登记才会生效。

## 新增预置角色

在 `backend/yuxi/modules/agents/presets/` 新增一个 Python 文件，导出 `PRESET = AgentPreset(slug=..., name=..., description=..., backend_id=..., context={...})`，`AgentPreset` 从 `yuxi.modules.agents.presets` 导入。

`slug` 是角色的稳定标识，`backend_id` 必须是 `AGENT_BACKENDS` 中已注册的键；`context` 沿用[智能体配置](./agents-config.md#基础字段)的字段，取值规则见[资源选择语义](./agents-config.md#资源选择语义)，`skills` 只能选普通共享和内置 Skill，插件通过 `plugins` 启用。角色模块只声明配置，不执行外部操作。

`app-init` 先用 `discover_agent_presets()` 递归读取 `presets/` 下所有不以 `_` 开头的 `.py`，导入模块并读取 `PRESET`，它不是 `AgentPreset` 或 slug 重复时失败；再用 `initialize_agent_presets()` 确认每个后端已注册后写入数据库。任一步失败，`app-init` 退出，依赖它成功完成的 API 和 worker 不会启动。

已存在的 slug 不会被覆盖：`ensure_preset` 遇到已有角色直接返回，管理员改过的名称、提示词和能力配置保持不变。`default-chatbot` 走默认智能体路径，已存在时只修复共享配置、描述和默认标记，不改 `context`。

发布代码并成功执行 `app-init` 后，到智能体管理页核对新增角色的名称、后端和能力配置，部署步骤见[部署参考](../advanced/deployment.md)。

## 新增执行后端

### 目录和注册

执行后端提供 Context schema、构图、流式执行与恢复接口；随服务发布的后端放在：

```text
backend/yuxi/modules/agents/runtime/agent_backends/<your_agent>/
├── __init__.py
├── context.py
└── graph.py
```

在 `agent_backends/__init__.py` 的字典里显式登记：

```python
AGENT_BACKENDS = {
    "ChatbotAgent": ChatbotAgent,
}
```

字典键是持久配置和接口使用的稳定后端 ID，改类名不会改变它；只建目录或导出类不会启用后端。`get_agent_backend(backend_id)` 每次返回一个新的轻量实例，后端不持有用户、线程或 Graph 缓存。`get_info()` 由基类提供，后端只提供 `name`、`description` 和 `context_schema`，`backend_id` 由注册字典补上。未知 ID 抛 `AgentBackendNotFoundError`，会话创建、定时运行和主动压缩转成 `ResourceNotFoundError`，接口返回 404，后端管理接口直接返回 404。

删除或改名注册项，会让引用旧 ID 的智能体在新建会话时失败。改动注册表时确认已有配置仍能解析，并重新检查执行图、中间件和运行边界。

### 最小实现

`get_graph` 有两类调用。worker 流式执行和主动压缩传入已准备的 Context 构图。取消服务清理等待点时传入 `checkpoint_only=True`：它只用 Run 的配置快照和归属字段构造 Context，不调用准备函数，所以这个分支不能要求 `_runtime_prepared`，也不加载真实模型、工具和 Skill 授权，只返回能读写同一 thread checkpoint 的图。

checkpoint_only 分支仍要给 `create_agent` 一个模型位置。平台提供 [CheckpointCleanupModel](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/checkpoint_cleanup.py) 作占位：它没有外部依赖，一旦被调用就抛 `RuntimeError`，清理只走状态 API。

正常分支用 `create_agent` 加 `load_chat_model(fully_specified_name=context.model)`、`context.system_prompt` 和同一 checkpointer 构图，未准备 Context 时抛 `ValueError`；`checkpoint_only` 分支用 `CheckpointCleanupModel()` 占位。清理图与执行图必须读写同一 thread 的 checkpoint，状态 schema 保持一致；每次构图独立。真实后端按 [Chatbot graph](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/agent_backends/chatbot/graph.py) 接入工具、文件 backend、Skills、审批、Summary、用量和会话协作 middleware。

### Context 准备

worker 和主动压缩在执行入口按同一顺序准备 Context：

1. `context = backend.context_schema()`；
2. `context.update_config(snapshot)` 装载持久配置。它只接受 Schema 声明为可配置的字段，并校验资源选择；
3. `context.update({...})` 注入已授权身份和运行覆盖，包括 thread、uid、run、turn、worker 和 Workdir；
4. `await prepare_agent_runtime_context(context)` 追加工作区提示词，给空模型补上系统默认模型，按当前用户解析资源和 Skill 快照。

准备完成后 `_runtime_prepared` 为真，`get_graph(context)` 只消费准备后的 Context，同一对象再次准备直接复用结果。用户不存在或已删除时抛 `PermissionError`；uid 为空时准备函数直接返回，worker 随后报「执行用户不存在，无法准备 Context」。

worker 用 `prepare_and_record_run_execution` 在构图前完成这四步，再把同一个 Context 交给流式接口。`stream_messages_with_state` 和 `stream_resume_with_state` 不准备也不校验 Context：传入未准备的 Context 时，示例和 Chatbot 会在 `get_graph` 里抛 `ValueError`；在 worker 之外调用由调用方按同样的顺序准备。两个接口接受 `context` 以及 callbacks、metadata、tags 和 run_name，不接受调用方传入的 `config`，线程、用户和步数上限由执行入口写入。

### 配置表单字段

配置字段在 `context.py` 里扩展 `BaseContext`：新增 dataclass 字段后，`get_configurable_items()` 自动暴露给详情接口和 `AgentRuntimeConfigForm`，保存值进入 `config_json.context`，`get_graph(context)` 消费准备后的 Context。字段定义、metadata、权限和保存结构见[自定义 Context 字段](./agents-config.md#自定义-context-字段)。

运行期 ID、worker 身份和权限快照要标成 `configurable: False`，否则会进入可保存配置；`hide: True` 只让字段不出现在表单里，不阻止写入。`metadata.auth` 只限制写入角色。

新增字段后，沿上述链路逐环检查测试和文档。

### 中间件和工具

资源权限和默认资源选择在 Graph 创建前处理，提示注入、工具动态开放、文件结果处理、state 更新和观测才放进 middleware。工具先注册进 ToolNode，再由插件激活与当前授权决定模型能否看到和调用，见[工具系统](./tools-system.md#工具组装流程)。

装配顺序和现有中间件见[中间件](./middleware.md)，沙盒文件与命令的边界见[沙盒机制](../mechanisms/sandbox.md)。Context 保留原始资源选择，每次运行按当前用户重新解析；Knowledge 在每次调用时复查当前读取权限与会话范围，见[知识库机制](../mechanisms/knowledge-base.md#agent-如何看到知识库)；Skill 投影在每次构图前由 `sync_agent_context_skills(context)` 刷新，执行边界还会再刷新一次。

新 middleware 不要绕过 `prepare_agent_runtime_context`，也不要用 Prompt、前端隐藏或 schema omission 代替后端授权。

## 检查清单

逐项确认：`BaseAgent` 子类在 `AGENT_BACKENDS` 中以稳定 ID 显式注册；`context_schema` 的默认值、字段权限和选项能正确渲染；`get_graph` 两条路径都编译出带同一 checkpointer 的图，两次运行各自使用自己的 Context 和资源；Graph 使用 Yuxi 的模型、工具、文件和 checkpoint 装配入口；工具副作用在执行处验证用户、路径和资源；新的模型可见输入、状态、文件或协议有正向和负向测试；相关 API、机制和用户文档已更新。

## 源码和测试

源码入口 `backend/yuxi/modules/agents/`，测试 `backend/test/unit/agents`、`backend/test/e2e`。改变持久配置、权限、模型可见输入、Run 生命周期或文件边界时，先按 [Yuxi Spec Loop](../develop-guides/spec-loop.md) 建立决策和验证范围。
