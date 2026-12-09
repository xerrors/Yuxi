<template>
  <BaseToolCall
    :tool-call="toolCall"
    :command="command"
    :hide-params="hideParams"
    :summary-only="isStop && Boolean(receipt)"
    :status="displayStatus"
    :error-label="statusText"
    :incomplete-label="statusText"
  >
    <template #header>
      <div class="sep-header">
        <span v-if="command" class="description">{{ command }}</span>
        <span v-else class="note">{{ title }}</span>
        <span v-if="entries" class="description">{{ entries.length }} 条</span>
        <span v-else-if="showReceiptStatus" class="note">{{ statusText }}</span>
      </div>
    </template>
    <template v-if="entries" #result>
      <ul v-if="entries.length" class="command-list">
        <li v-for="item in entries" :key="item.command_id">
          <code>{{ item.command || '命令' }}</code>
          <span>{{ commandStatus(item) }}</span>
        </li>
      </ul>
      <div v-else class="command-hint">当前对话没有命令</div>
    </template>
    <template v-else-if="receipt" #result>
      <div v-if="receipt.truncated" class="command-hint">输出已截断，仅显示保留内容</div>
      <div v-if="receipt.output_incomplete === true" class="command-hint" role="note">末尾输出可能缺失</div>
      <pre v-if="receipt.output" class="command-output">{{ receipt.output }}</pre>
      <template v-else-if="receipt.result_tail">
        <div class="command-hint">没有新增输出，以下是已保存的输出末尾</div>
        <pre class="command-output">{{ receipt.result_tail }}</pre>
      </template>
      <div v-else class="command-hint">{{ isWait ? '没有新增输出' : '暂无输出' }}</div>
    </template>
  </BaseToolCall>
</template>

<script setup>
import { computed } from 'vue'
import BaseToolCall from '../BaseToolCall.vue'
import { getToolCallId, getToolCallDisplayStatus, parseToolCallArgs } from '../toolRegistry'
import { commandStatus, getCommandResult } from '../../../model/toolCallProjection.js'

const props = defineProps({ toolCall: { type: Object, required: true } })
const args = computed(() => parseToolCallArgs(props.toolCall) ?? {})
const toolName = computed(() => getToolCallId(props.toolCall))
const isWait = computed(() => toolName.value === 'wait_command')
const isStop = computed(() => toolName.value === 'stop_command')
const hideParams = computed(() => toolName.value === 'execute' || isWait.value || isStop.value)
const command = computed(() => typeof args.value.command === 'string' ? args.value.command : '')
const result = computed(() => getCommandResult(props.toolCall))
const entries = computed(() => Array.isArray(result.value) ? result.value : null)
const receipt = computed(() => entries.value ? null : result.value)
const statusText = computed(() => receipt.value ? commandStatus(receipt.value) : undefined)
const displayStatus = computed(() => getToolCallDisplayStatus(props.toolCall))
const showReceiptStatus = computed(() =>
  receipt.value &&
  !['error', 'incomplete'].includes(displayStatus.value) &&
  (isStop.value || receipt.value.status !== 'exited' || receipt.value.exit_code !== 0)
)
const title = computed(() => {
  if (isStop.value) return '停止命令'
  if (!isWait.value) return '执行命令'
  if (entries.value || !args.value.command_id) return '查看命令'
  return displayStatus.value === 'running' ? '等待命令结果' : '查询命令结果'
})
</script>

<style scoped>
.command-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 12px;
  font-size: 12px;
  color: var(--gray-600);
}
.command-output, .command-list code {
  overflow-wrap: anywhere;
  user-select: text;
}
.command-output {
  margin: 6px 0 0;
  white-space: pre-wrap;
  color: var(--gray-800);
  font-size: 12px;
  line-height: 1.5;
}
.command-hint { margin-top: 4px; color: var(--gray-600); font-size: 12px; }
.command-list { max-height: 240px; overflow: auto; padding: 0; margin: 0; }
.command-list li { padding: 6px 0; }
.command-list li + li { border-top: 1px solid var(--gray-150); }
.command-list code { flex: 1 1 14em; color: var(--gray-800); white-space: pre-wrap; }
</style>
