<template>
  <BaseToolCall v-if="isList" :tool-call="toolCall" :appearance="appearance" summary-only>
    <template #header>
      <div class="sep-header">
        <span class="note">{{ status === 'completed' ? '查看了' : '查看' }}{{ listScope }}会话</span>
        <span v-if="status === 'completed' && listSessions" class="description">{{ listSessions.length }} 个</span>
      </div>
    </template>
  </BaseToolCall>
  <div v-else class="cooperation-event">
    <div class="cooperation-event-row">
      <component :is="eventIcon" :size="15" class="event-icon" aria-hidden="true" />
      <span class="event-action">{{ waitingForDispatchedTasks ? '等待本轮派发的任务' : action }}</span>
      <span v-if="targets.length" class="event-targets">
        <template v-for="(target, index) in targets" :key="target.sessionId || index">
          <component
            :is="target.sessionId && cooperationView ? 'button' : 'span'"
            :type="target.sessionId && cooperationView ? 'button' : undefined"
            class="event-target"
            :title="target.name || '会话信息尚未返回'"
            @click="target.sessionId && cooperationView?.openSession(target.sessionId)"
          >
            <FallbackAvatar v-if="target.sessionId" :name="target.name" :seed="target.sessionId" kind="session" :size="18" shape="rounded" decorative />
            <span>{{ target.name || '会话' }}</span>
          </component>
        </template>
      </span>
      <span v-if="status === 'error'" class="event-state">操作失败</span>
      <span v-else-if="status === 'waiting' && !waitingForDispatchedTasks" class="event-state">等待中</span>
      <span v-else-if="status === 'running' && !waitingForDispatchedTasks" class="event-state">进行中</span>
      <span v-else-if="status === 'incomplete'" class="event-state">已中断</span>
      <span v-else-if="waitReasonLabel" class="event-state">{{ waitReasonLabel }}</span>
    </div>
    <ul v-if="waitResults.length" class="wait-results" aria-label="等待结果">
      <li v-for="result in waitResults" :key="result.key" class="wait-result">
        <div v-if="showResultTargets || result.status !== 'completed'" class="wait-result-heading">
          <span v-if="showResultTargets">{{ result.name }}</span>
          <span :class="{ 'wait-result-failed': result.status === 'failed' }">{{ result.label }}</span>
        </div>
        <details v-if="result.preview" class="wait-result-details" :open="defaultExpanded || undefined">
          <summary>
            <span class="wait-result-preview">{{ result.preview }}…</span>
            <span class="wait-result-expand">展开结果</span>
            <span class="wait-result-collapse">收起结果</span>
          </summary>
          <p class="wait-result-body">{{ result.body }}</p>
        </details>
        <p v-else-if="result.body" class="wait-result-body">{{ result.body }}</p>
      </li>
    </ul>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { CirclePlus, Clock, Workflow, Send, Square, CircleAlert } from '@lucide/vue'
import BaseToolCall from '../BaseToolCall.vue'
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'
import { getToolCallId, getToolCallStatus, parseToolCallArgs, parseToolCallResult } from '@/modules/session/model/toolCallProjection'
import {
  COOPERATION_ACTIONS,
  cooperationThreadId,
  getCooperationToolTargets,
  getCooperationWaitReason
} from '@/modules/session/model/cooperationToolView'

const props = defineProps({
  toolCall: { type: Object, required: true },
  toolCalls: { type: Array, default: () => [] },
  appearance: { type: String, default: 'timeline' },
  defaultExpanded: { type: Boolean, default: false },
  cooperationView: { type: Object, default: null }
})
const calls = computed(() => props.toolCalls.length ? props.toolCalls : [props.toolCall])
const toolId = computed(() => getToolCallId(props.toolCall))
const action = computed(() => COOPERATION_ACTIONS[toolId.value])
const status = computed(() => getToolCallStatus(props.toolCall))
const isList = computed(() => toolId.value === 'list_sessions')
const listSessions = computed(() => {
  const result = parseToolCallResult(props.toolCall)
  return Array.isArray(result?.sessions) ? result.sessions : null
})
const listScope = computed(() => {
  const result = parseToolCallResult(props.toolCall)
  const scope = result?.scope || parseToolCallArgs(props.toolCall).scope
  if (!scope && listSessions.value) return ''
  return scope === 'all' ? '历史' : '本项目'
})
const waitReasonLabels = {
  results_ready: '结果已就绪',
  nothing_to_wait_for: '本轮暂无待办任务',
  user_message: '收到用户补充',
  session_message: '收到协作消息',
  timeout: '等待超时'
}
const waitReasonLabel = computed(() => {
  const reason = getCooperationWaitReason(props.toolCall)
  const args = parseToolCallArgs(props.toolCall)
  return reason === 'nothing_to_wait_for' && (args.thread_id || args.target)
    ? '目标空闲'
    : waitReasonLabels[reason]
})
const eventIcon = computed(() => {
  if (status.value === 'error') return CircleAlert
  if (toolId.value === 'wait' || toolId.value.startsWith('wait_')) return Clock
  if (toolId.value === 'create_session') return CirclePlus
  if (toolId.value === 'cancel_turn') return Square
  if (['send_message', 'submit_input'].includes(toolId.value)) return Send
  return Workflow
})
const targets = computed(() => {
  const context = props.cooperationView || { sessions: [], tasks: new Map() }
  const items = calls.value.flatMap((call) => getCooperationToolTargets(call, context))
  const unique = items.filter((target, index) => !target.sessionId || items.findIndex((item) => item.sessionId === target.sessionId) === index)
  return unique.length || toolId.value === 'wait' ? unique : [{ name: '' }]
})
const waitingForDispatchedTasks = computed(() =>
  toolId.value === 'wait' && !targets.value.length && ['waiting', 'running'].includes(status.value)
)

const terminalLabels = { completed: '已完成', failed: '任务失败', cancelled: '已取消' }
const waitResults = computed(() => {
  if (toolId.value !== 'wait' || status.value !== 'completed') return []
  const items = parseToolCallResult(props.toolCall)?.results
  if (!Array.isArray(items)) return []

  const shown = new Set()
  return items.flatMap((item, index) => {
    if (item?.terminal !== true || !Object.hasOwn(terminalLabels, item.status)) return []
    // 同一轮次可能对应多条派发输入，正文只展示一次。
    const key = item.turn_id ? `turn:${item.turn_id}` : `input:${item.input_id || index}`
    if (shown.has(key)) return []
    shown.add(key)

    const value = item.status === 'completed' ? item.output : item.error?.message
    const body = typeof value === 'string' && value.trim() ? value : (item.status === 'completed' ? '无正文' : '')
    const excerpt = body.trimStart().split('\n', 4).join('\n').slice(0, 280).trimEnd()
    return [{
      key,
      name: targets.value.find((target) => target.sessionId === cooperationThreadId(item))?.name || '会话',
      status: item.status,
      label: terminalLabels[item.status],
      body,
      preview: excerpt.length < body.trim().length ? excerpt : ''
    }]
  })
})
const showResultTargets = computed(() => targets.value.length > 1 || waitResults.value.length > 1)
</script>

<style scoped lang="less">
.cooperation-event {
  padding: 4px 0; min-width: 0; color: var(--gray-600); font-size: 13px;
  &:hover { color: var(--gray-800); }
}
.cooperation-event-row { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 8px; min-width: 0; min-height: 26px; line-height: 26px; }
.event-icon { flex-shrink: 0; margin-top: 5px; }
.event-action, .event-state { flex-shrink: 0; }
.event-state { font-size: 12px; }
.event-targets { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 12px; min-width: 0; }
.event-target { display: inline-flex; align-items: center; gap: 6px; min-width: 0; max-width: min(240px, 100%); vertical-align: middle; }
.event-target > span:last-of-type { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.event-target :deep(.fallback-avatar) { flex-shrink: 0; }
.event-target svg { flex-shrink: 0; }
button.event-target {
  font: inherit; color: inherit; line-height: inherit; border: 0; padding: 0; background: transparent; cursor: pointer; text-align: left;
  &:focus-visible { outline: 2px solid var(--main-300); outline-offset: 2px; border-radius: 3px; }
}
.wait-results {
  display: grid;
  gap: 8px;
  list-style: none;
  margin: 2px 0 4px 7px;
  padding: 3px 0 3px 15px;
  border-inline-start: 1px solid var(--gray-200);
}
.wait-result { min-width: 0; }
.wait-result-heading {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 2px;
  color: var(--color-text-secondary);
  font-size: 12px;
}
.wait-result-failed { color: var(--color-error-700); }
.wait-result-body, .wait-result-preview {
  margin: 0;
  color: var(--color-text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.wait-result-details summary {
  cursor: pointer;
  list-style: none;
  &:focus-visible { outline: 2px solid var(--main-300); outline-offset: 2px; }
  &::-webkit-details-marker { display: none; }
}
.wait-result-preview { display: block; }
.wait-result-expand, .wait-result-collapse { color: var(--main-600); }
.wait-result-collapse, .wait-result-details[open] .wait-result-preview,
.wait-result-details[open] .wait-result-expand { display: none; }
.wait-result-details[open] .wait-result-collapse { display: inline; }
</style>
