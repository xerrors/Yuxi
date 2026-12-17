# 使用 API Key 调用 Yuxi

外部系统用 API Key 调用 Yuxi，不经过浏览器登录。前提：实例已初始化，Key 所属用户已绑定部门，生产环境有 HTTPS 入口。入口是「设置 → API Key」和管理接口 `POST /api/user/apikey/`。

## 调用身份

服务端按 `yxkey_` 前缀区分凭据。未绑定 APP 的 `agents` 或 `full` Key 按所属用户解析，与网页共用会话、工作区和智能体，不隔离不同 Key 创建的会话，也不接受 `X-End-User-Id`；绑定 `app_id` 后按该 APP 的终端用户解析，可带该 Header，不带时用 APP 默认终端用户；`knowledge` Key 始终按所属用户解析，`app_id` 不参与。

绑定 APP 的 Key 运行时，共享智能体按 Key 所属用户的读取授权判断可见性，知识库、Skill 和插件引用的资源按终端用户授权解析，见[资源权限](../mechanisms/resource-permissions.md)。

## 创建 API Key

界面默认权限 `agents`；除 `knowledge` 外，选择「APP 终端用户身份」必须填写 APP 标识。完整密钥只显示一次。

管理接口省略 `access_level` 时默认 `full`，创建本人身份的 Key 时省略 `app_id`：

```http
POST /api/user/apikey/
Authorization: Bearer <your-jwt>
Content-Type: application/json

{"name": "外部客服系统", "access_level": "agents", "app_id": "crm-service"}
```

`name` 必填；`request_id` 为 8–64 个字符，同一实例内唯一；`app_id` 为 1–64 个字符，以字母或数字开头；`expires_at` 留空表示永不过期；`user_id` 和 `department_id` 只有超级管理员能填，且 `department_id` 必须与该用户当前部门一致。响应中的 `secret` 是完整密钥，请立即放进密钥管理器，不要写进日志或仓库。

响应丢失时，用同一用户、同一 `request_id` 和相同参数重试会拿到同一个 secret；意图不同、Key 已撤销或主密钥已轮换时返回 `409`，需换新的 `request_id`。

超级管理员可管理全部 Key，其他用户只能操作自己的。更新时省略 `app_id` 保持原绑定，显式传 `null` 才切回本人身份，历史 APP 会话和文件不迁移。禁用、过期、撤销或所属用户被删除后旧 secret 停止认证；删除部门时，创建时填写了 `department_id` 且指向该部门的 Key 同时撤销。

## 权限级别决定可调用的路径

| 权限 | 可以调用 | 超出范围时 |
| --- | --- | --- |
| `agents` | `/api/v1/agents` 及其子路径 | 其他路径返回 `403` |
| `knowledge` | `/api/mcp` 和五个只读知识库工具 | 知识库管理和上传接口返回 `403`，未注册的工具路径返回 `404` |
| `full` | 所有路径，仍受所属用户的权限约束 | 只接受产品登录凭据的接口返回 `403` |

知识库工具和 MCP 始终按 Key 所属用户解析可见知识库，绑定 APP 不改变这个身份；请求体和结果见[知识库 HTTP 查询](./knowledge-base-api.md#外部查询接口)。

## 发出第一个请求

生产环境使用反向代理的 HTTPS 地址，密钥放在 `Authorization` 请求头。智能体对话走 [Agents Public API](./agents-public-api.md)：创建 Session 时 `agent_id` 填智能体 slug，创建和事件提交都要带 `Idempotency-Key`。

```bash
curl --fail https://yuxi.example.com/api/v1/agents/sessions \
  -H 'Authorization: Bearer yxkey_<your-secret>' \
  -H 'X-End-User-Id: crm-user-42' \
  -H 'Idempotency-Key: crm-thread-0001' \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"default-chatbot","input":[{"role":"user","content":[{"type":"input_text","text":"请总结资料"}]}]}'
```

`X-End-User-Id` 取 1 至 128 个字符，不能有首尾空白，格式不符返回 `422`，终端用户已停用返回 `403`；后续查询和订阅要带同一个 Header。响应中的 `id` 是公开 Session，`yuxi.receipt.input_id` 只表示输入已接收，需轮询 `GET /api/v1/agents/sessions/{session_id}/inputs/{input_id}` 直到消费，再读 `/turns/{turn_id}` 的状态与结果。

## 失败处理

`401` 表示密钥缺失或已失效，`403` 表示路径超出权限级别或身份不符，`404` 表示资源不存在或当前身份看不到。完整 Schema 与状态码以部署实例的 `<base-url>/docs` 为准，调度和 worker 恢复见[Agent 输入队列与调度](../mechanisms/agent-request-queue.md)。
