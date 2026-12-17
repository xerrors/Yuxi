# 评估智能体回答

平台没有内置的智能体评估，没有数据集、并发、评分和结果存储，npm CLI 也没有 `yuxi agent eval`。评估脚本通过 [Agents Public API](../advanced/agents-public-api.md) 驱动真实会话，再回读持久结果。首次接入先看[运行一次公开 Agent 对话](../intro/agents-api-quickstart.md)。

开始前需要一套已启动的 Yuxi、可用的聊天模型、一个已保存的智能体，以及 Public API 凭据（登录 JWT，或 `agents`、`full` API Key，见[API Key 接入](../advanced/api-key-integration.md)）。评估会真实调用模型，为每个样本创建会话和工作目录，智能体还可能在沙盒里执行命令，先在测试环境跑通。Yuxi 只在 Turn 的 `yuxi.usage` 记录用量，不代为计费，按用户计量见[按用户统计模型用量](../advanced/model-usage-tracking.md)。跑完一轮的标志是每题都拿到最终回答、工具调用、用量和时延，失败样本与答案质量分开记账。

## 两种评估的分工

检索质量下降时先用[知识库检索评估](../intro/evaluation.md)定位：它在知识库详情页运行，输入 `query`、`gold_chunk_ids`、`gold_answer`，给出 `recall@K`、`f1@K`、`answer_correctness`、`overall_score`，结果存在 PostgreSQL。智能体评估测的是完整任务，模型、提示词、工具、MCP、知识范围和沙盒共同决定结果，结果由脚本自己保存；它只能从本轮公开内容里看到智能体调用了哪些工具和参数。

## 1. 准备样本和评分规则

每行一个 JSON 对象，字段由脚本决定。下面两个样本读取 `id`、`input` 和 `must_include`，后者必须是不含空白词的非空字符串列表：

```json
{"id":"leave-01","input":"年假怎么申请？","must_include":["年假","审批"]}
{"id":"leave-02","input":"试用期有年假吗？","must_include":["试用期"]}
```

平台不提供评分，先写清什么算通过：核对最终回答是否包含指定事实、是否出现预期的工具调用，或把回答交给评判模型打分。关键词只能当冒烟检查：样本 `leave-02` 要求回答包含 `试用期`，智能体答“试用期没有年假”同样命中，却与正确答案相反；判断事实是否正确要靠评判模型或人工复核。

每题保存一行结果：样本 ID、Session ID、Input ID、Turn ID、`result_run_id`、Turn 状态、最终回答、工具调用、`yuxi.usage`、Run 的 `timing`、分数和失败原因。

创建会话的幂等键要稳定且每个样本唯一，例如 `<评估轮次>-<样本 ID>`，长度 1–128。同一身份用同一键重放相同请求会返回原会话和原回执，不会重新执行；同一键换内容返回 `409`。重跑新一轮要换轮次标识，否则样本命中旧会话。单条输入上限 32768 字符，一次提交最多 20 条消息，其余限制见[创建与提交消息](../advanced/agents-public-api.md#创建与提交消息)。

## 2. 固定被测配置

提示词、工具和知识范围来自保存的智能体定义。创建请求支持 `agent_id`、`input`、`stream`、`title`、`project_id`、`tool_approval_mode`、`agent.model`、`yuxi.mcps` 和 `yuxi.attachment_file_ids`，未定义的字段返回 `422`，完整字段以部署实例的 `/openapi.json` 为准。要比较两套配置就准备两个智能体，或用 `agent.model` 覆盖模型；创建响应的 `agent.model` 是本轮实际使用的模型。

`stream=true` 时创建响应是长期 SSE，脚本要读 `id` 和回执就不要传 `stream`。

`tool_approval_mode` 只支持 `default` 和 `always_trust`，省略按 `default` 处理。`default` 下，`execute`、`stop_command`、Project 之外的写入和新建定时任务会停在 `requires_action` 等待人工决定，批量评估命中等待点的样本记未评分。`always_trust` 会放行沙盒命令和文件写入，只在隔离的测试环境使用，并确认没有生产任务。

## 3. 逐题运行并读取结果

1. `GET /api/v1/agents` 确认 `agent_id` 可见；每项只有 `id`、`object`、`name`、`description`，不含模型和工具配置。
2. `POST /api/v1/agents/sessions` 带 `Idempotency-Key` 创建会话并提交首个输入，返回 `201`，取 `id` 和 `yuxi.receipt.input_id`；回执只证明持久接收，`turn_id` 和 `run_id` 为空。省略 `project_id` 会创建隐式 Project 和 Workdir。
3. `GET /api/v1/agents/sessions/{session_id}/inputs/{input_id}` 轮询到 `turn_id` 非空；带附件的输入在 `attachment_status=ready` 之前不会创建 Turn。
4. `GET /api/v1/agents/sessions/{session_id}/turns/{turn_id}` 轮询到 `completed`、`failed` 或 `cancelled`；`requires_action` 按 `yuxi.waitpoint` 处理。
5. 工具过程读 `GET /api/v1/agents/sessions/{session_id}/turns/{turn_id}/items`，时延和失败类型读 `GET /api/v1/agents/sessions/{session_id}/runs/{run_id}`。

完成标志是 `status` 为 `completed`，`yuxi.result_run_id` 指向本轮顶层 Run。`yuxi.output` 里 `type=message` 且 `phase=final_answer` 的条目，其 `content` 中 `type=output_text` 的 `text` 是最终回答，`yuxi.output` 为 `null` 表示这一轮没有最终输出。`yuxi.usage` 给出 `input_tokens`、`output_tokens`、`total_tokens`，`complete=false` 表示有模型调用没记到用量。Run 的 `timing` 给出 `dispatch_latency_ms`、`model_first_output_latency_ms`、`total_latency_ms`。模型正文结束、SSE 结束、Run `interrupted` 或 `yielded` 都不算这一轮完成，只认目标 Turn 的终态。

需要实时观察时订阅 `GET /api/v1/agents/sessions/{session_id}/events`，断线带 `Last-Event-ID` 续订，收到 `yuxi.session.resync` 时回读目标 Turn。

## 4. 一个可复核的例子

完整调用顺序照[运行一次公开 Agent 对话](../intro/agents-api-quickstart.md)实现，剩下的是样本和判分规则：

```json
{"id":"leave-02","input":"试用期有年假吗？","must_include":["试用期"]}
```

`must_include` 缺失、不是列表、为空或含空白词时，在创建会话前就记未评分。返回 `None` 表示未评分，0 或 1 表示关键词命中与否：

```python
def score(turn, must_include):
    if turn.get("status") != "completed":
        return None
    if not isinstance(must_include, list) or not must_include:
        return None
    if not all(isinstance(word, str) and word.strip() for word in must_include):
        return None
    items = (turn.get("yuxi") or {}).get("output") or []
    text = "".join(part.get("text", "") for item in items
                   if item.get("type") == "message" and item.get("phase") == "final_answer"
                   for part in item.get("content") or [] if part.get("type") == "output_text").strip()
    return None if not text else int(all(word in text for word in must_include))
```

每一轮用轮次标识隔离，重跑换新值。

命中下面任何一条就结束这一题，记未评分：

- 创建响应缺少 `id` 或 `input_id`，或任一次请求返回非 2xx、超时、响应不是 JSON：不去请求不存在的 Turn。
- 输入在消费前被取消，或到时限仍未创建 Turn。
- Turn 停在 `requires_action`，或到时限仍未结束：提交 `agent.session.input.cancel`，用 `yuxi.turn_id` 固定目标。取消被接收只说明请求已持久接收，Turn 收敛为 `cancelled` 之前 `yuxi.cancellation_pending` 为 `true`，这段时间不判分；取消返回 `409` 或请求失败时要人工回读这一轮状态。
- Turn 是 `failed` 或 `cancelled`，或 `completed` 但没有 `phase=final_answer` 的正文。

这一分只说明关键词命中，不说明事实正确。未绑定 APP 的 Key 不接受 `X-End-User-Id`，绑定 APP 的 Key 用它区分终端用户，见[身份与作用域](../advanced/agents-public-api.md#身份与作用域)。

## 5. 超时和并发

服务端单次执行时限由 `YUXI_JOB_TIMEOUT_SECONDS` 决定，默认 3600 秒，到期后 Run 结算为 `failed`，`error_type` 为 `execution_timeout`，规则见[输入队列与调度](../mechanisms/agent-request-queue.md#状态与故障恢复)。脚本自己设截止时间，到点提交取消，收敛前不判分。

每个样本用一个会话：同一会话内的顺序不是固定 FIFO，后提交的样本可能并入正在运行的 Turn 并共用上下文。并发上限来自 worker 执行槽（`ARQ_MAX_JOBS`，默认 140，与后台作业共用）、模型供应商配额和沙盒，先从低并发逐档加压，容量核算见 [Agent 并发容量](../advanced/agent-concurrency-capacity.md)。共用 `project_id` 会让样本共享同一个 Workdir，工具能读到其他样本写下的文件；要隔离就省略它，接受每个会话各自创建隐式 Project 和目录。

## 6. 失败处理

- 创建或提交返回 `422`、`409`：`422` 来自模型不可用、审批模式不支持、字段未知或输入超限，`409` 来自幂等键已用于其他意图或当前状态不允许。修正后换新键提交，不要重放同一请求体。
- `turn_id` 一直为空：附件未就绪（`attachment_status=preparing`，原因在 `attachment_error`）或队列已暂停，等准备完成或恢复队列。
- Turn `failed`：`error` 只有 `code=internal_error` 和公开消息，到 Run 详情读 `error_type`，区分 `execution_timeout`、`worker_error`、`worker_interrupted`、`worker_lease_expired`。失败样本单独记账，不混进答案质量的平均分。
- Turn `requires_action`：按 `yuxi.waitpoint` 提交 `yuxi.session.input.resume`；不打算人工介入就取消这一轮，记未完成。
- 提交响应丢失：用原键查 `GET /api/v1/agents/sessions/{session_id}/receipt?idempotency_key=<key>`，`404` 只表示还没查到；重放同一请求和同一键，不要生成新键。
- 取消后队列暂停：取消会暂停保留的待办输入，需要继续时提交 `yuxi.session.input.continue`。
- 收尾归档：`POST /api/v1/agents/sessions/{session_id}/archive`，有活跃 Turn 或待处理 Input 时返回 `409`，归档后历史仍可读。
