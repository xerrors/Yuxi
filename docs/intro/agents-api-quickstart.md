# 运行一次公开 Agent 对话

外部应用开发者用 cURL 跑通首轮对话：创建会话、提交输入、读到本轮回答。

前置条件：管理员已配置好聊天模型和 Agent，并创建了绑定 APP 的 `agents` API Key。身份和权限见[API Key 接入](../advanced/api-key-integration.md)，字段、事件和错误见[Agents Public API](../advanced/agents-public-api.md)。需要 curl 7.76 及以上、`jq` 和 `python3`。

## 调用身份与幂等键

`X-End-User-Id` 只适用于绑定 APP 的 Key：省略时用该 APP 的默认终端用户，带上时服务端在该 APP 内解析出独立终端用户；本人 Key 和 JWT 带它返回 `403`。同一会话的查询要带同一个值，换值就是另一个终端用户。

创建会话和提交事件都要带 `Idempotency-Key`，长度 1–128 个字符。重试复用同一键和同一请求体，改了请求体才换新键，否则返回 `409`。

## 跑通首轮

幂等键在子 shell 外生成，并在 POST 前打印；失败重试沿用打印的键和同一请求体，不要重新生成。请求不跟随重定向：301/302 会把 POST 变成 GET。Input 最多轮询 60 次、Turn 最多 120 次，间隔 5 秒；HTTP 失败即打印正文并停止。`agent_id` 填管理员提供的 Agent ID。

```bash
KEY=${KEY:-$(python3 -c 'import uuid; print(uuid.uuid4())')}
printf 'Idempotency-Key=%s\n' "$KEY" >&2
(
  set -eu
  BASE_URL='https://yuxi.example.com'
  API_KEY='yxkey_<your-secret>'
  END_USER_ID='integration-user-42'
  BODY='{"agent_id":"default-chatbot","input":"用一句话介绍你的能力"}'
  AUTH=(-H "Authorization: Bearer $API_KEY" -H "X-End-User-Id: $END_USER_ID")
  CURL=(--silent --show-error --fail-with-body --max-time 30 "${AUTH[@]}")

  created=$(curl "${CURL[@]}" --request POST -H "Idempotency-Key: $KEY" \
    -H 'Content-Type: application/json' -d "$BODY" \
    "$BASE_URL/api/v1/agents/sessions") || { printf '%s\n' "$created" >&2; exit 1; }
  session_id=$(printf '%s' "$created" | jq -er '.id')
  input_id=$(printf '%s' "$created" | jq -er '.yuxi.receipt.input_id') || {
    printf '回执里没有 input_id。\n' >&2; exit 1; }
  printf 'session_id=%s input_id=%s\n' "$session_id" "$input_id" >&2

  turn_id=''
  for attempt in $(seq 60); do
    input=$(curl "${CURL[@]}" "$BASE_URL/api/v1/agents/sessions/$session_id/inputs/$input_id") ||
      { printf '%s\n' "$input" >&2; exit 1; }
    turn_id=$(printf '%s' "$input" | jq -r '.turn_id // empty')
    if [ -n "$turn_id" ]; then break; fi
    sleep 5
  done
  [ -n "$turn_id" ] || {
    printf 'Input 约 5 分钟内没有绑定 Turn，可能已取消；用同一个 input_id 再查。\n' >&2; exit 3; }
  printf 'turn_id=%s\n' "$turn_id" >&2

  status=''
  for attempt in $(seq 120); do
    turn=$(curl "${CURL[@]}" "$BASE_URL/api/v1/agents/sessions/$session_id/turns/$turn_id") ||
      { printf '%s\n' "$turn" >&2; exit 1; }
    status=$(printf '%s' "$turn" | jq -r '.status')
    case "$status" in
      completed) break ;;
      failed|cancelled) printf 'Turn %s 状态为 %s。\n' "$turn_id" "$status" >&2; exit 2 ;;
      requires_action)
        printf '%s' "$turn" | jq -c '.yuxi.waitpoint' >&2
        printf 'Turn 停在等待点；按等待点提交后，用同一个 turn_id 继续查询，不要重跑本脚本。\n' >&2
        exit 4 ;;
    esac
    sleep 5
  done
  [ "$status" = completed ] || {
    printf 'Turn 约 10 分钟内没有完成；用同一个 turn_id 再查。\n' >&2; exit 3; }

  printf '%s' "$turn" | jq -r '[(.yuxi.output // [])[]
    | select(.type == "message" and .phase == "final_answer")
    | .content[]? | select(.type == "output_text") | .text] | join("\n")'
)
```

## 读懂输出

`201` 只说明会话和输入已落库，工作在后台执行。`status=consumed` 后 `turn_id` 固定为本轮 Turn；`queued` 和 `in_progress` 表示本轮还没结束。脚本只在 `completed` 时提取正文，其余终态和等待点都以非零退出。

最终正文在目标 Turn 的 `yuxi.output`：`phase=final_answer` 的助手消息里，`type=output_text` 的文本块按顺序拼接。`yuxi.output` 为 `null` 说明这一轮没有明确输出。

## 失败后恢复

脚本以非零退出时，按打印的 ID 查原对象，不要换新键重跑。

- 创建响应丢失：用同一身份、同一幂等键、同一请求体重放，得到同一个会话和回执。
- 提交消息的响应丢失：`GET /api/v1/agents/sessions/{session_id}/receipt?idempotency_key=...` 取回 `input_id`；返回 `404` 说明原请求可能仍在途，用原键重放同一请求。
- `failed` 或 `cancelled`：看 `error` 和 `yuxi.runs` 里的 `error_message`。
- 停在等待点：按 `yuxi.waitpoint` 提交，此时提交普通消息返回 `409`；再用同一个 `turn_id` 查询。

错误正文是 `{"detail": ...}`。排障时记录 ID 和状态码，不要记录完整 Key 和用户消息。
