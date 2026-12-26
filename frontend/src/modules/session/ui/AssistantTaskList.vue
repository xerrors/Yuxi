<script setup>
import { computed, onBeforeUpdate, onUpdated, ref, useId } from 'vue'
import { AtSign, ChevronDown, ChevronRight, FileText, RefreshCw } from '@lucide/vue'
import { getSessionAttentionLabel } from '../model/cooperationAttention'

const props = defineProps({
  sessions: { type: Array, default: () => [] },
  error: { type: String, default: '' },
  canReference: { type: Boolean, default: false }
})
defineEmits(['open', 'refresh', 'reference'])
const historyOpen = ref(false)
const historyId = useId()
const listRef = ref(null)
const taskGroups = computed(() => {
  const attention = []
  const active = []
  const completed = []
  for (const session of props.sessions.toReversed()) {
    if (getSessionAttentionLabel(session)) attention.push(session)
    else if ((session.turn_status || session.run_status) === 'completed' && !session.has_pending_input) completed.push(session)
    else active.push(session)
  }
  return { attention, active, completed }
})

// 轮询会重排待办或把完成的任务移入历史，浏览器移动节点时可能丢失键盘焦点。
let focusedControl
onBeforeUpdate(() => {
  const active = listRef.value?.ownerDocument?.activeElement
  focusedControl = active && listRef.value.contains(active) ? active : null
})
onUpdated(() => {
  const previous = focusedControl
  focusedControl = null
  if (!previous || previous.ownerDocument.activeElement !== previous.ownerDocument.body) return
  const fallback = listRef.value?.querySelector('.task-history-toggle') || listRef.value?.querySelector('button')
  const target = previous.isConnected ? previous : fallback
  target?.focus()
})

/** 轨迹入口与引用按钮使用同一任务名称。 */
const taskName = session => session.title || session.name || '委派任务'

/** 先表达当前执行与等待原因，再表达尚未执行的后续输入。 */
const status = (session) => {
  const state = session.turn_status || session.run_status
  if (state === 'cancelling') return '取消中'
  if (state === 'waiting') {
    return { approval: '等待审批', answer: '等待回答', cooperation: '等待协作' }[session.waiting_for] || '等待中'
  }
  if (session.run_status === 'pending') return '排队中'
  if (state === 'running') return '进行中'
  if (session.has_pending_input) return session.queue_paused ? '后续已暂停' : '排队中'
  return { pending: '排队中', completed: '已完成', failed: '失败', cancelled: '已取消' }[state] || '已就绪'
}
</script>

<template>
  <section v-if="sessions.length || error" class="assistant-tasks" aria-label="委派任务">
    <div class="task-heading">
      <span>{{ taskGroups.attention.length ? '待我处理' : '委派任务' }}</span>
      <button type="button" class="lucide-icon-btn" aria-label="刷新委派任务" @click="$emit('refresh')">
        <RefreshCw :size="14" aria-hidden="true" />
      </button>
    </div>
    <p v-if="error" class="task-error" role="alert">{{ error }}</p>
    <div ref="listRef" class="task-list">
      <template v-for="(group, kind) in taskGroups" :key="kind">
        <h3 v-if="kind === 'active' && group.length && taskGroups.attention.length">委派任务</h3>
        <button
          v-if="kind === 'completed' && group.length"
          type="button"
          class="task-history-toggle"
          :aria-expanded="historyOpen"
          :aria-controls="historyOpen ? historyId : undefined"
          @click="historyOpen = !historyOpen"
        >
          <component :is="historyOpen ? ChevronDown : ChevronRight" :size="14" aria-hidden="true" />
          已完成 <span class="task-history-count">{{ group.length }}</span>
        </button>
        <div v-if="group.length && (kind !== 'completed' || historyOpen)" :id="kind === 'completed' ? historyId : undefined">
          <div v-for="session in group" :key="session.session_id" class="task-item">
            <button
              type="button"
              class="task-row"
              :data-session-id="session.session_id"
              :aria-label="`查看任务轨迹：${taskName(session)}，${status(session)}`"
              @click="$emit('open', session.session_id, session.title || session.name)"
            >
              <FileText :size="16" aria-hidden="true" />
              <span class="task-title" :title="taskName(session)">{{ taskName(session) }}</span>
              <span class="task-status" :class="{ attention: kind === 'attention' }">{{ status(session) }}</span>
              <ChevronRight :size="14" aria-hidden="true" />
            </button>
            <button
              v-if="canReference"
              type="button"
              class="task-reference lucide-icon-btn"
              :aria-label="`在对话中引用：${taskName(session)}`"
              title="在对话中引用"
              @click="$emit('reference', session)"
            >
              <AtSign :size="15" aria-hidden="true" />
            </button>
          </div>
        </div>
      </template>
    </div>
  </section>
</template>

<style scoped>
.assistant-tasks { display: flex; flex-direction: column; gap: 4px; margin-top: 12px; }
.task-heading { display: flex; align-items: center; justify-content: space-between; font-size: 14px; }
.task-list h3 { margin: 8px 0 4px; font: inherit; font-size: 13px; }
.task-status.attention { color: var(--color-warning-900); background: var(--color-warning-50); border-radius: 4px; padding: 2px 6px; }
.task-list { max-height: min(240px, 40vh); overflow-y: auto; }
.task-heading button { display: grid; place-items: center; width: 32px; height: 32px; padding: 0; border: 0; border-radius: 6px; background: transparent; color: inherit; cursor: pointer; }
.task-heading button:hover { background: var(--gray-50); color: var(--color-text); }
.task-heading button:focus-visible { outline: 2px solid var(--main-color); outline-offset: 1px; }
.task-item { display: flex; align-items: center; border-top: 1px solid var(--border-surface); }
.task-item:first-child { border-top: 0; }
.task-history-toggle, .task-reference { display: inline-flex; align-items: center; justify-content: center; min-height: 32px; border: 0; border-radius: 6px; background: transparent; color: var(--color-text-secondary); cursor: pointer; }
.task-history-toggle { gap: 6px; width: 100%; justify-content: flex-start; padding: 4px 8px; font-size: 12px; }
.task-history-count { color: var(--color-text-tertiary); }
.task-reference { flex: none; width: 32px; }
.task-row { display: flex; flex: 1; min-width: 0; align-items: center; gap: 8px; width: 100%; min-height: 36px; padding: 6px 8px; border: 0; border-radius: 6px; background: transparent; color: var(--color-text); cursor: pointer; text-align: left; }
.task-row > svg { flex-shrink: 0; color: var(--color-text-secondary); }
.task-history-toggle:hover, .task-reference:hover, .task-row:hover { background: var(--gray-50); }
.task-history-toggle:focus-visible, .task-reference:focus-visible, .task-row:focus-visible { outline: 2px solid var(--main-color); outline-offset: -2px; }
.task-title { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; }
.task-status { flex: none; color: var(--color-text-secondary); font-size: 12px; }
.task-error { margin: 4px 8px; color: var(--color-error-500); font-size: 12px; }
</style>
