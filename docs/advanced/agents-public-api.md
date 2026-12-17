# Agents Public API

本节覆盖调用身份、状态含义、错误码、幂等与兼容边界，以及各接口的字段和示例。

首次接入先按[运行一次公开 Agent 对话](../intro/agents-api-quickstart.md)跑通创建、接收和读结果。

部署实例的 `/docs#/agents-public-v1` 与 `/openapi.json` 给出生成的字段、类型、限制和示例。

正文把 `/api/v1/agents/sessions/...` 简写为 `/sessions/...`，把 `/api/v1/agents/files/{file_id}` 简写为 `/files/{file_id}`，拼请求前补全前缀。

运行时机制见[Agent 输入队列与调度](../mechanisms/agent-request-queue.md)。

## 身份与作用域

凭据决定能看见哪些 Agent、Thread 和文件。

- 登录用户用 JWT 调用，作用域是本人。
- 个人集成用未绑定 APP 的 `agents` 或 `full` Key，以密钥所属用户身份访问同一产品作用域。
- 外部应用用绑定 `app_id` 的 `agents` API Key。服务端从 Key 决定 APP，客户端的 `X-App-Id` 不改变作用域。

绑定 APP 的 Key 可以带 `X-End-User-Id`，服务端在 Key 所属用户和 APP 内解析出独立终端用户；不带时使用该 APP 的默认终端用户。后续查询和订阅要带相同 Header。该值必须是 1–128 个、首尾无空白的字符，否则返回 `422`；终端用户已停用返回 `403`。JWT 和未绑定 APP 的 Key 不接受这个 Header，带上（包括本人 UID）返回 `403`；权限级别不是 `agents` 或 `full` 的 Key 调用本协议同样返回 `403`。

APP 终端用户不能访问产品 Thread 或 Workspace，也无法发现、读取或运行私有 Agent，默认终端用户同样受限。JWT 和未绑定 APP 的个人 Key 可以使用自己的私有 Agent；系统管理员治理他人的私有定义走产品管理接口。完整规则见[资源权限](../mechanisms/resource-permissions.md)。

## 状态与结果怎么读

协议把“已接收”和“已算完”分开：

接收：创建返回 `201`，事件提交返回 `202`，只表示输入和回执已提交。

消息提交、转引导、取消单条 Input 的回执只有 `input_id`；恢复、取消当前轮、继续队列的回执指向原控制目标。

排队：Input 在消费时固定 Turn/Run，pending 的 follow-up 和 steer 的 Turn/Run ID 为空。

结果：`yuxi.result_run_id` 指向本轮唯一的顶层 Run，`yuxi.output` 只来自它。模型正文结束，或 Run `interrupted`、`yielded`，都不表示 Turn 完成。

当前轮：`yuxi.current_turn` 是最新一轮的概览，排队输入可能属于另一轮；相邻 Turn 完成不能结算当前提交。

`status` 取最新一轮的公开状态：没有轮次为 `idle`；执行中和协作等待为 `in_progress`；需要回答或审批为 `requires_action`；最新一轮成功、失败或取消直接返回对应终态；最新一轮排队中，或当前轮已结束且有未暂停的排队输入时，也是 `in_progress`。后续输入能否接收由等待点和队列门禁决定，不由 `status` 单独决定。

Turn 资源（`object=agent.session.turn`）在详情、列表和 SSE 事件里投影相同。

核心字段：`id`、`session_id`、`agent_id`、状态、Unix 秒时间、错误和用量。`started_at` 是本轮首次执行的时间，恢复 Run 不重置。

核心状态：`queued`、`in_progress`、`requires_action`、`completed`、`failed`、`cancelled`；取消清理期间保持 `in_progress`。核心 `usage` 为 `null`，Yuxi 用量在 `yuxi.usage`。

详情额外给出 `current_run_id`、`result_run_id`、`waitpoint`、`cancellation_pending`、`runs` 和 `output`。`cancellation_pending=true` 表示本轮已接受取消，仍在停止或清理。

SSE 订阅覆盖同一 Session 的多轮工作，单轮终态后连接保持打开；调用方按 Turn ID 观察 `completed`、`failed`、`cancelled`，回读持久结果后主动关闭连接。连接最长保持 `RUN_SSE_MAX_CONNECTION_MINUTES`（默认 30 分钟），空闲时每 `RUN_SSE_HEARTBEAT_SECONDS`（默认 15 秒）发送一次 `yuxi.session.heartbeat`，结束后用 `Last-Event-ID` 续订。创建时带 `stream=true` 会先返回 `agent.session.created`，其 `session` 就是同一份 Session 响应。

## 错误与重试

错误体保留 FastAPI 的 `{detail: ...}` 结构，校验错误的 `detail` 可以是数组。

`400`：操作不适用于当前对象，包括游标不属于当前作用域、上传缺文件名或超 5 MiB、产物路径不是普通文件。

`401`：缺少有效 JWT 或 API Key。

`403`：凭据或终端身份不允许，包括 Key 权限级别不足、JWT 或本人 Key 带 `X-End-User-Id`、终端用户已停用、产物路径越权、读取审计。

`404`：资源不存在或当前作用域不可见，包括 Session、Turn、Input、Run、回执、文件草稿、附件。

`409`：幂等键对应另一意图，或当前生命周期不允许，包括改意图重放、等待回答或审批时发普通消息、取消清理期间发普通消息、队列未暂停时继续、归档仍有在途工作、文件草稿已提交、个人空间已满。

`413`：产物下载超过 1 GiB。

`422`：字段、图片、配置、事件类型或游标无效，包括未知字段、图片不是内联 data URL 或超限、模型或审批模式不可用、`agent.model` 显式 `null`、事件游标无效或版本不兼容、文件草稿已过期、同一文件重复绑定。

超时或响应丢失时，用原幂等键重试同一意图；改了意图必须换新键。各接口的生成文档列出适用错误与处理方向。

## 幂等与兼容

创建和事件提交都必须带长度为 1–128 的 `Idempotency-Key`，缺失或长度不符返回 `422`。同一身份、同一 Session、同一键重复提交相同意图返回首次回执，不会重新入队；改变命令、目标、内容或附件顺序返回 `409`。查询超时不要另发一条提交，同一键的请求由同一幂等边界串行处理。

主路径 `/api/v1/agents/sessions` 对齐 [OpenAI Agents Sessions](https://developers.openai.com/api/docs/guides/agents-api/sessions) 的核心子集：保存的 Agent、字符串或消息数组初始输入、消息与取消事件、公开持久 Items 和 `agent.session.*` 输出。Yuxi 扩展包括 FIFO 队列、显式 steer、人工回答与通用工具审批、接收回执与 Input/Run 查询、协作树控制。客户端按这里描述的协议和部署实例的 OpenAPI 集成，上游 SDK 支持的其他能力不作接口承诺。

## 创建与提交消息

Thread 是长期对话，Turn 是一轮工作，Run 是其中一段有执行 owner 的运行。每次普通消息提交保存为独立 Input：`follow_up` 逐条 FIFO，`steer` 在消费时按接收序号合批。线程空闲且队列未暂停时领取优先队头并创建 Turn/Run；运行中在安全边界消费 steer，在同一 Turn 创建下一 Run；回答或审批也在同一 Turn 创建下一 Run。

### 创建

`POST /api/v1/agents/sessions` 可传 `agent_id`、`title`、`project_id`、`agent.model`、`tool_approval_mode`、`input`、`yuxi.attachment_file_ids`、`yuxi.mcps` 和 `stream`。

`agent_id` 是可见 Agent 的 slug；`tool_approval_mode` 只接受 `default` 或 `always_trust`，其他值返回 `422`。`input` 是文本字符串（1–32768 字符）或 1–20 条有序 `user` 消息，每条消息的 `content` 是 1–18 个内容块，支持 `input_text`（不超过 32768 字符）和内联 `data:image/...;base64,...` 的 `input_image`；省略 `input` 创建空会话。附件和 `stream=true` 都要求同时提供非空输入，否则返回 `422`。

```bash
curl --fail "$BASE_URL/api/v1/agents/sessions" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'X-End-User-Id: crm-user-42' \
  -H 'Idempotency-Key: crm-thread-0001' \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"default-chatbot","input":[{"role":"user","content":[{"type":"input_text","text":"你好"}]}]}'
```

### 提交消息

`POST /api/v1/agents/sessions/{session_id}/events` 的 `events` 恰好包含一个事件，消息事件可带 1–20 条有序消息。

```bash
curl --fail -X POST "$BASE_URL/api/v1/agents/sessions/$SESSION_ID/events" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'X-End-User-Id: crm-user-42' \
  -H 'Idempotency-Key: crm-message-0002' \
  -H 'Content-Type: application/json' \
  -d '{"events":[{"type":"agent.session.input.message","yuxi":{"mode":"follow_up"},"input":[{"role":"user","content":[{"type":"input_text","text":"请继续"}]}]}]}'
```

`202` 的响应体就是这次提交的接收回执，字段与创建响应里的 `yuxi.receipt` 相同；事件提交不回传 Session 资源。

```json
{
  "object": "yuxi.session.event.accepted",
  "event_id": "<receipt-id>",
  "session_id": "<session-id>",
  "input_id": "<input-id>",
  "turn_id": null,
  "run_id": null,
  "status": "accepted"
}
```

`input_id` 是后续查询 Input 的入口。消息提交、转引导和取消单条 Input 的回执只有 `input_id`；恢复和取消当前轮的回执带 `turn_id`、`run_id`；继续队列在领取到队头时带这两个 ID；整树停止和继续的回执三个 ID 都为空。SSE 的 `yuxi.session.input.accepted` 把三个 ID 放在 `yuxi` 下，并多带 `input_type`。

`yuxi.mode` 决定排队方式：

`follow_up` 按 FIFO 排队；`steer` 排在所有 follow-up 前面，引导当前轮；省略时服务在 Thread 锁内决定，有运行中的工作时用 steer，会话空闲时用 follow-up。正在等待用户回答、审批或取消清理时拒绝普通消息（`409`）；协作等待时默认用 steer 并在同一 Turn 处理，显式 `follow_up` 则进入队列。

普通消息不接受 `yuxi.turn_id`，接收回执不返回 mode。待领取的 steer 可以逐条取消；即使发送期间当前 Turn 已结束，steer 仍会优先开启新 Turn。

### 配置的作用域

`yuxi.mcps` 追加到会话并被后续输入继承，与创建时的 Agent Context MCP 取并集去重，省略或空列表不移除已有选择；`yuxi.attachment_file_ids` 只归本次 Input；`yuxi.model` 只覆盖本次 follow-up，steer 带显式模型或审批配置返回 `422`。持久选择不代表授权，工具装配和出站仍按当前执行用户复查权限。

## 图片与文件附件

### 内联图片

消息内容块使用 `{"type":"input_image","image_url":"data:image/png;base64,..."}`，保留实际 MIME 和完整 data URL；远程图片 URL 不支持，返回 `422`。每条消息最多 10 张，base64 总量最多 80 MiB，超出返回 `422`。内置 nginx 只对 Thread 创建和消息事件两个入口放行 100 MiB 请求体，其他 `/api/` 请求仍是 20 MiB，外层代理也要配置相应上限。内联图片不会生成 Workdir 文件，需要文件操作或 Agent OCR 时把图片作为文件附件上传。

### 文件草稿

`POST /api/v1/agents/files` 接收 multipart 的 `file`，单文件上限 5 MiB，缺少文件名或超出上限返回 `400`，个人空间已满返回 `409`。成功返回 `201` 文件草稿资源：

```json
{"id":"0123456789abcdef0123456789abcdef","object":"file","filename":"report.pdf","bytes":1024,"mime_type":"application/pdf","created_at":1791504000,"expires_at":1791590400,"status":"draft"}
```

上传不创建 Session，也不写入 Workdir 或对话历史。草稿在 24 小时内提交，过期后读取或绑定返回 `422`。`GET /files/{file_id}` 读取草稿信息，不可见返回 `404`，已提交返回 `409`；`DELETE /files/{file_id}` 删除未提交草稿及其派生资源，返回 `{"id":"<file-id>","object":"file.deleted","deleted":true}`。未提交的过期原文件和派生资源在同作用域后续上传时清理。服务端管理存储地址，调用方只保存 `id`。

```bash
curl --fail "$BASE_URL/api/v1/agents/files" \
  -H "Authorization: Bearer $API_KEY" \
  -F 'file=@report.pdf'
```

### 随提交绑定附件

创建和后续消息统一使用提交级 `yuxi.attachment_file_ids`，每次最多 20 个，每个 ID 为 32 位。两种提交都校验用户、APP、有效期和已有归属：草稿不存在或不可访问返回 `404`，同一文件重复绑定返回 `422`。接收时绑定 `input_id`，消费时把本次全部文件绑定该 Input 的最后一条用户 Message；附件属于整个提交，内联图片属于各自消息。旧的 `input[].yuxi.attachment_file_ids` 返回 `422`。

```json
{"agent_id":"default-chatbot","input":[{"role":"user","content":[{"type":"input_text","text":"请总结报告"}]}],"yuxi":{"attachment_file_ids":["0123456789abcdef0123456789abcdef"]}}
```

### 产物预览与下载

`?preview=true` 获取预览。

DOCX、PPTX、XLS、XLSX 返回原始文件字节、对应 `Content-Type` 和 `X-Yuxi-Preview-Type: office`；此前把 Office 预览交给 PDF 阅读器的客户端需按响应头改用 Office 渲染或保存原件。原生 PDF 仍返回 `application/pdf`。

音视频预览返回原始文件字节和 `X-Yuxi-Preview-Type`（`audio` 或 `video`），客户端获授权读取字节后自行解码。

预览原件上限 30 MiB，超限返回 `supported: false` 的 JSON。`?download=true` 可下载不超过 1 GiB 的原件，超出返回 `413`。

`POST /sessions/{session_id}/artifacts/save` 把已授权产物复制到用户工作区，请求体是 `{"path":"<产物路径>","destination_path":"<工作区目录>"}`，未知字段返回 `422`。

```json
{"path":"reports/summary.pdf","destination_path":"/reports"}
```

省略 `destination_path` 时保存到 `/saved_artifacts`，目录不存在会创建；显式给出的目录必须已存在，不存在返回 `404`，不是目录返回 `400`，越权或含 `..`、`\`、`://` 的路径返回 `403`。目标目录已有同名文件时不覆盖，自动追加 ` (1)`、` (2)`…，重命名 1000 次仍冲突返回 `409`。成功返回 `{"name","source_path","saved_path","saved_artifact_url"}`，`saved_artifact_url` 可用同一会话的产物接口再次读取；来源不是普通文件返回 `400`，来源不存在返回 `404`，超过 1 GiB 返回 `413`。

## 等待、取消与队列

### 等待点

Turn 等待用户回答或审批时普通消息被拒绝（`409`）；协作等待时 steer 可以唤醒当前 Turn，follow-up 进入 FIFO 队列。Turn 的 `yuxi.waitpoint` 提供 `id`、`kind` 和应回答的问题或应决策的工具调用。

恢复事件必须提供 `turn_id`、`waitpoint_id`，并按等待点完整提交 `answer` 或 `approval`：

```json
{"events":[{"type":"yuxi.session.input.resume","turn_id":"<turn-id>","waitpoint_id":"<waitpoint-id>","response":{"type":"answer","answers":[{"question_id":"<question-id>","answer":"确认"}]}}]}
```

旧等待点、已被消费的等待点或重复改变意图返回 `409`；回答或审批没有覆盖等待点的全部问题、调用或顺序不对，返回 `422`。

### 取消当前轮

官方取消事件为 `agent.session.input.cancel`，可用 `yuxi.turn_id`、`yuxi.expected_run_id` 固定目标；省略目标时在事务内选择当前 Turn，幂等重试仍取消首次选定的 Turn，指定的 Run 已变化或 Turn 已结束返回 `409`。取消使当前 Turn 收敛，有 pending 输入时暂停保留的队列，空队列不设置暂停；当前 Run 收尾后结束取消，人工等待点先清理 checkpoint。已经提交的沙盒命令由 Runner 继续处理，按编号停止命令见[对话后台命令](../mechanisms/sandbox.md#对话后台命令)。

### 恢复队列与取消单条输入

`yuxi.session.input.continue` 在清理完成后显式解除暂停并领取原优先队头，队列未暂停或当前 Turn 尚未结束时返回 `409`。用户向暂停的会话发送新消息时，解除目标队列暂停并优先单独执行这条消息，之后恢复旧队列；附件未就绪时旧队列继续等待，旧 steer 不与恢复消息合批。`yuxi.session.input.cancel_input` 只移除指定的待处理 Input，不冒充尚未创建的 Turn；Input 不存在返回 `404`，已被领取或取消返回 `409`。

## 读取与事件

### 分页

Session、Turn 和 Items 列表都返回 `{object:"list", data, first_id, last_id, has_more}`，参数为 `after`、`limit`、`order`。

Session 默认每页 50 条，Turn 和 Items 默认 20 条，`limit` 为 1–100。

默认 `order=desc`，把上一页的 `last_id` 作为 `after` 读取更早内容；`order=asc` 从最早内容开始。

Items 的游标必须属于当前 Session，指定 Turn 时还必须属于该 Turn，否则返回 `400`。

排队和已取消的 Input 从 `/queue` 或 `/inputs/{input_id}` 读取。只有消费后的正式 Message 进入 Items；内部 prompt、checkpoint 和未登记的助手审计不进入 Items。

### 更新与搜索

`POST /sessions/{session_id}` 更新会话，字段都可省略，省略表示保持原值。

请求体：`{"agent":{"model":"<provider:model>"},"yuxi":{"title":"新标题","is_pinned":true,"tool_approval_mode":"always_trust"}}`。

模型用 `agent.model`，消息级覆盖用事件的 `yuxi.model`。`agent.model` 显式 `null` 没有重置语义，返回 `422`。

标题去空白后必须为 1–255 字符，否则返回 `422`；归档会话不能修改模型或审批模式，返回 `409`。更新响应是同一 Session 资源。

会话配置取自创建时的 Agent Context 和默认值，之后修改保存的 Agent 或系统默认值不改变该会话。

更新模型与审批模式只影响之后接收的新输入；已接收的队列输入、当前 Turn 和恢复执行保留原配置。

`GET /sessions/search` 用 `q`（1–200 字符）搜索当前作用域的会话标题和可见历史消息，支持 `agent_id`、`limit`（1–50，默认 20）和 `offset`，返回 `{items, has_more, limit, offset}`，每个 item 带 `session`、`matched_count`、`message_id`、`latest_match_at` 和 `snippets`。

`POST /sessions/{session_id}/viewed` 没有请求体，也不需要 `Idempotency-Key`。它把当前作用域最新的终态顶层 Run 记为已查看并返回同一 Session 资源，会话不可见返回 `404`；没有终态 Run 或已记为已查看时不改状态，仍返回 `200`。`yuxi.unread` 只由这个标记决定，标记已读不改变 `status` 和 `last_active_at`。

### SSE 事件

`GET /sessions/{session_id}/events` 订阅整个 Thread。每条 SSE 的 `data` 就是一个公开事件，`event` 等于其 `type`，`id` 是订阅 cursor；`event_id` 标识逻辑事件，Redis 重放保持稳定，与 cursor 分开。`session_id` 是真实 Thread ID，`yuxi.run_id` 是业务执行段。

接收回执 `yuxi.session.input.accepted`。

正文：`agent.session.turn.item.added` / `.done`、`agent.session.turn.content_part.added` / `.done`、`agent.session.turn.output_text.delta` / `.done`。

工具复用 item 事件，类型为 `function_call` 和 `function_call_output`，按 `call_id` 关联。

整轮：`agent.session.turn.created` / `.in_progress` / `.completed` / `.failed` / `.cancelled`；人工等待 `yuxi.session.turn.waiting`。

原始推理：`yuxi.session.turn.reasoning.delta` / `.done`，不表达 reasoning summary。

执行段与状态：`yuxi.session.run.created`、`yuxi.session.run.settled`、`yuxi.session.turn.state`。

恢复与重试：`yuxi.session.turn.context_compression`、`yuxi.session.turn.model_retry`、`yuxi.session.resync`。

连接维护：`yuxi.session.heartbeat`。

服务端不再发布 `yuxi.session.turn.capability_limited`。按事件名订阅的旧客户端收不到能力受限通知，应改为读取 `yuxi.session.turn.state` 的 `agent_state.warnings`，或在轮次结束后读 `/sessions/{session_id}/state` 的同名列表。

客户端按 `item_id`、`output_index`、`content_index` 合并：delta 追加，done 用完整值替换，已进入终态的 item 会拒绝迟到的增量。只有 Turn 的 `result_run_id` 对应的输出使用 `phase=final_answer`，其他输出为 commentary。Yuxi 不会因为工具名称相同就把它伪装成 OpenAI 托管搜索、命令或 MCP。

`Last-Event-ID` 使用 v2 cursor 续订；Redis 增量过期时发送 `yuxi.session.resync`，客户端缓冲新事件、重读 items 和快照，再按稳定 ID 合并。已完成正文与工具结果先持久化再发送完成边界，进行中的内容依赖短期 Redis 重放，不承诺逐 token 落库。

## 断线恢复

创建响应丢失时，重放相同 `POST /sessions` 请求、身份和幂等键，得到原 Session 与 `yuxi.receipt`。已有 Session 的提交响应丢失时，先用原键查询回执：

```bash
curl --fail --get "$BASE_URL/api/v1/agents/sessions/$SESSION_ID/receipt" \
  -H "Authorization: Bearer $API_KEY" \
  -H 'X-End-User-Id: crm-user-42' \
  --data-urlencode 'idempotency_key=crm-message-0002'
```

回执 `404` 只表示该次查询尚未发现已提交记录，原请求仍可能在途；重放原意图与原键由同一幂等边界串行处理，查询超时保留原命令与键，不生成另一条提交。

接收后用 `input_id` 查询 Input：`pending` 等待消费，`cancelled` 表达排队取消，`consumed` 的 `turn_id`、`run_id` 指向固定执行归属。

观察目标 Turn 的持久状态，完成后读取该 Turn 的 `yuxi.output`，归属由 `result_run_id` 决定；`in_progress` 继续观察，`requires_action` 按 waitpoint 提交回答或审批。

SSE 断开后保留最后一条已成功处理事件的 `id`，通过 `Last-Event-ID` 重连；收到 resync 时暂停事件应用，分页读取目标 Turn 的 Items 和 Turn 资源，合并成功后推进游标。HTTP 200、EOF、正文 done 和 Run settled 都不能代替目标 Turn 终态；事件过期或未收到任何 delta 时，仍可从持久 Turn 输出取得结果。
