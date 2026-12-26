<template>
  <section ref="mailbox" class="mailbox" aria-label="助理收件箱" :class="{ split }">
    <div v-if="!standalone" v-show="split || !selected" class="mail-index" :aria-busy="loading">
      <AssistantInboxToolbar
        v-model:folder="folder" v-model:filters="searches[folder]" :loading="loading"
        :sources="page.sources" :tasks="page.tasks" @refresh="refresh"
      />
      <div ref="listing" class="mail-scroll mail-list">
        <p v-if="error" role="alert" class="mail-note failure">{{ error }} <button type="button" @click="read()">重试</button></p>
        <button v-if="page.failed_count && !filtered" type="button" class="failure-link" @click="filters.failed = true">
          <CircleAlert :size="14" />{{ page.failed_count }} 封处理失败<ChevronRight :size="14" />
        </button>
        <p v-if="page.incomplete" role="status" class="mail-note">部分工作文件未能读取，关联信息可能不完整。</p>
        <template v-for="group in groups" :key="group.key">
          <button v-if="group.events.length > 1" type="button" class="conversation"
            :aria-expanded="expanded.has(group.key)" @click="toggle(group.key)">
            <ChevronDown v-if="expanded.has(group.key)" :size="15" /><ChevronRight v-else :size="15" />
            <span>{{ group.subject.slice(7) }}</span>
            <small>{{ group.events.length }} 封</small>
            <span v-if="group.events.some(item => item.failure_stage)" class="failure">有失败</span>
            <span v-else-if="group.events.some(item => ['answer', 'approval'].includes(item.waiting_for))">等待你处理</span>
          </button>
          <template v-if="group.events.length === 1 || expanded.has(group.key)">
            <button
              v-for="item in group.events" :key="item.inbox_id" :data-inbox-id="item.inbox_id" type="button" class="mail-row"
              :aria-current="readingId === item.inbox_id ? 'true' : undefined" :aria-label="rowLabel(item)"
              @click="open(item.inbox_id)" @keydown.up.prevent="stepRow(item, -1)" @keydown.down.prevent="stepRow(item, 1)"
            >
              <span class="row-heading">
                <component :is="item.recipient ? Send : icons[item.source] || Mail" :size="14" aria-hidden="true" />
                <bdi v-if="item.sender || item.recipient" class="row-source" :title="(item.sender || item.recipient).uid">
                  {{ (item.sender || item.recipient).username }}
                </bdi>
                <span v-else class="row-source">{{ label(item) }}</span>
                <span v-if="item.mail_count > 1" class="mail-count">{{ item.mail_count }} 封</span>
                <span v-if="item.followed" class="followed">已关注</span>
                <span v-if="item.failure_stage || item.error" class="failure">处理失败</span>
                <span v-else-if="item.execution_status === 'waiting'" class="followed">{{ outcome(item) }}</span>
                <time :datetime="item.received_at" :title="formatFullDateTime(item.received_at)">{{ formatChatTime(item.received_at) }}</time>
              </span>
              <span class="mail-title" :title="item.title">{{ item.title }}</span>
              <span class="mail-snippet">{{ snippet(item) }}</span>
            </button>
          </template>
        </template>
        <p v-if="!groups.length && !error" role="status" class="mail-note">
          {{ loading ? '正在读取信件…' : filtered ? '没有符合条件的信件' : sent ? '还没有发出的站内信' : '暂无来信' }}
        </p>
        <button v-if="page.next_cursor" class="load-more" type="button" :disabled="loading" @click="read(page.next_cursor)">
          {{ loading ? '正在加载…' : '加载更早的信件' }}
        </button>
      </div>
    </div>
    <div v-if="readingId" class="mail-reader" :aria-busy="reading" @keydown.esc="back">
      <header v-if="!standalone" class="reader-tools">
        <button v-if="!split" class="back" type="button" @click="back"><ArrowLeft :size="15" />{{ sent ? '已发送' : '收件箱' }}</button>
        <span v-else>{{ sent ? '已发送' : '收件' }}<template v-if="current?.mail_count > 1"> · {{ current.mail_count }} 封往来</template></span>
        <div v-if="position >= 0 && events.length > 1">
          <button type="button" aria-label="上一封" title="上一封" :disabled="position === 0" @click="move(-1)"><ChevronUp :size="16" /></button>
          <button type="button" aria-label="下一封" title="下一封" :disabled="position === events.length - 1" @click="move(1)"><ChevronDown :size="16" /></button>
        </div>
        <button type="button" aria-label="刷新信件" title="刷新信件" :disabled="reading" @click="readLetter()"><RefreshCw :size="15" /></button>
      </header>
      <div ref="reader" tabindex="-1" class="mail-scroll reading">
        <p v-if="letterError" role="alert" class="mail-note failure">{{ letterError }} <button type="button" @click="readLetter()">重试</button></p>
        <p v-if="letter.incomplete && !split" class="mail-note">部分工作文件未能读取，关联信息可能不完整。</p>
        <AssistantLetter v-if="current" :key="readingId" :event="current" :queue="letter.queue" :source-label="label(current)"
          :correspondence="letter.correspondence" :loading="reading" @more="readLetter($event)"
          @trace="emit('trace', $event)" @record="emit('record', $event)" @reference="emit('reference', $event)" />
        <p v-else-if="reading" role="status" class="mail-note">正在读取原件…</p>
      </div>
    </div>
    <div v-else-if="split" class="empty-reader" aria-hidden="true"><Mail :size="24" /></div>
  </section>
</template>

<script setup>
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { useDocumentVisibility, useElementSize } from '@vueuse/core'
import { ArrowLeft, Bot, ChevronDown, ChevronRight, ChevronUp, CircleAlert, FlaskConical, GitPullRequest, Mail, RefreshCw, Send } from '@lucide/vue'
import { formatChatTime, formatFullDateTime } from '@/shared/lib/time'
import { groupLetters, outcome } from '../model/assistantInbox'
import { useAssistantMailPage } from '../model/useAssistantMailPage'
import AssistantInboxToolbar from './AssistantInboxToolbar.vue'
import AssistantLetter from './AssistantLetter.vue'

const props = defineProps({ active: Boolean, standalone: Boolean, initialId: String })
const emit = defineEmits(['trace', 'record', 'select', 'reference'])
const icons = { github: GitPullRequest, agent: Bot, debug: FlaskConical }
const mailbox = ref(null)
const listing = ref(null)
const reader = ref(null)
const { width } = useElementSize(mailbox)
const split = computed(() => !props.standalone && width.value >= 760)
const visibility = useDocumentVisibility()
const visible = computed(() => props.active && visibility.value === 'visible')
const folder = ref('inbox')
const sent = computed(() => folder.value === 'sent')
const searches = reactive({
  inbox: { q: '', day: '', source: '', task_id: '', followed: false, failed: false },
  sent: { q: '', day: '' }
})
const filters = computed(() => searches[folder.value])
const filtered = computed(() => Object.values(filters.value).some(Boolean))
const selected = ref(props.initialId || '')
const expanded = reactive(new Set())

const query = computed(() => ({ folder: folder.value, ...filters.value, q: filters.value.q.trim() }))
const list = useAssistantMailPage(query)
const { page, loading, error, read } = list
const events = computed(() => page.value.events || [])
const groups = computed(() => groupLetters(events.value))
// 仅宽栏预览第一封。收窄后回到列表，用户明确选过的信则继续阅读。
const readingId = computed(() => selected.value || (split.value && events.value[0]?.inbox_id) || '')
const position = computed(() => events.value.findIndex(event => event.inbox_id === readingId.value))
const detail = useAssistantMailPage(computed(() => ({ folder: folder.value, inbox_id: readingId.value })))
const { page: letter, loading: reading, error: letterError, read: readLetter } = detail
const current = computed(() => letter.value.events?.find(item => item.inbox_id === readingId.value))

/** 自动预览也要保留阅读位置，防止后台新信把正在翻看的记录顶走。 */
function readingHistory() {
  return current.value && (detail.paged || reader.value?.scrollTop > 40)
}

watch(() => props.initialId, id => {
  if (id) folder.value = 'inbox'
  if (id || !sent.value) selected.value = id || ''
})

watch([query, visible], ([params, active], [previous, wasActive], cleanup) => {
  if (props.standalone) return
  const changed = previous && params !== previous
  if (changed) {
    if (params.folder === previous.folder || !props.initialId || sent.value) select('')
    const { sources, tasks } = page.value
    list.clear()
    page.value = { sources, tasks }
    expanded.clear()
    listing.value?.scrollTo(0, 0)
  }
  if (!active) return
  const resume = !wasActive && !selected.value && !filtered.value && !list.paged && !readingHistory() &&
    (listing.value?.scrollTop || 0) <= 40
  let timer
  if (!page.value.events || resume) {
    loading.value = true
    timer = setTimeout(() => read(), changed && params.q !== previous.q && params.folder === previous.folder ? 230 : 0)
  }
  cleanup(() => { clearTimeout(timer); list.cancel() })
}, { immediate: true })

watch([readingId, visible, folder], ([id, active, box], [previous, , previousBox], cleanup) => {
  const changed = id !== previous || box !== previousBox
  if (changed) {
    detail.clear()
    nextTick(() => reader.value?.scrollTo(0, 0))
  }
  if (!active || !id) return
  // 切回浏览器标签或侧栏时保留已经翻出的往来和阅读位置。
  if (!changed && readingHistory()) return
  void readLetter()
  cleanup(detail.cancel)
}, { immediate: true })

function refresh() {
  void read()
  if (readingId.value) void readLetter()
}

function label(item) {
  return (letter.value.sources || page.value.sources)?.find(source => source.id === item.source)?.label ||
    ({ assistant_mail: '站内信', agent: '智能体', debug: '模拟投递', github: 'GitHub' })[item.source] || item.source
}

function rowLabel(item) {
  if (item.recipient) return '查看发给 ' + item.recipient.username + ' 的站内信 ' + item.title
  if (item.sender) return '查看来自 ' + item.sender.username + ' 的站内信 ' + item.title
  return '查看来信 ' + item.title
}

function snippet(item) {
  const text = item.error || item.content || outcome(item)
  return text?.slice(0, 180).replace(/\s+/g, ' ').trim()
}

function toggle(key) {
  if (expanded.has(key)) expanded.delete(key)
  else expanded.add(key)
}

/** 主聊天的卡片只定位收到的原件，已发送的选中状态留在邮箱内。 */
function select(id) {
  selected.value = id
  emit('select', sent.value ? '' : id)
}

function open(id) {
  select(id)
  if (!split.value) nextTick(() => reader.value?.focus({ preventScroll: true }))
}

function focusRow(id) {
  nextTick(() => {
    const row = Array.from(listing.value?.querySelectorAll('[data-inbox-id]') || []).find(el => el.dataset.inboxId === id)
    row?.focus({ preventScroll: true })
    row?.scrollIntoView({ block: 'nearest' })
  })
}

function stepRow(item, offset) {
  const target = events.value[events.value.indexOf(item) + offset]
  if (target) goTo(target, split.value)
}

function move(offset) {
  const item = events.value[position.value + offset]
  if (item) goTo(item, true)
}

function goTo(item, preview) {
  const group = groups.value.find(group => group.events.includes(item))
  if (group?.events.length > 1) expanded.add(group.key)
  if (preview) open(item.inbox_id)
  if (split.value || !preview) focusRow(item.inbox_id)
}

function back() {
  if (props.standalone) return
  const id = readingId.value
  if (!split.value) select('')
  focusRow(id)
}
</script>

<style scoped>
.mailbox { display: flex; flex: 1; min-width: 0; min-height: 0; color: var(--color-text); font-size: 13px; }
.mail-index, .mail-reader { display: flex; flex: 1; flex-direction: column; min-width: 0; min-height: 0; }
.split .mail-index { flex: 0 0 clamp(310px, 34%, 400px); border-right: 1px solid var(--border-surface); }
.mail-scroll { flex: 1; overflow-y: auto; min-height: 0; overscroll-behavior: contain; scrollbar-width: thin; }
.mail-list { padding: 4px 8px 20px; }
button { display: flex; align-items: center; gap: 6px; border: 0; border-radius: var(--radius-control); cursor: pointer; font: inherit; color: inherit; background: transparent; padding: 6px 8px; min-height: 30px; }
button:disabled { cursor: default; opacity: .4; }
button:not(:disabled):hover { background: var(--gray-50); }
button:not(:disabled):active { background: var(--gray-100); }
button:focus-visible { outline: 2px solid var(--main-color); outline-offset: -2px; }
.mail-row, .conversation { width: 100%; text-align: left; }
.mail-row { position: relative; display: grid; grid-template-columns: minmax(0, 1fr); gap: 3px; padding: 11px 10px; line-height: 1.5; }
.mail-row + .mail-row::before { content: ''; position: absolute; inset: 0 10px auto; height: 1px; background: var(--border-surface); }
.mail-row[aria-current='true'] { background: var(--main-40); box-shadow: inset 2px 0 var(--main-color); }
.mail-row[aria-current='true']::before, .mail-row[aria-current='true'] + .mail-row::before { display: none; }
.row-heading, .reader-tools, .reader-tools div, .empty-reader { display: flex; align-items: center; }
.row-heading { gap: 7px; color: var(--color-text-secondary); }
.row-heading svg, .row-heading time, .row-heading .failure, .mail-count { flex: none; }
.row-heading time { margin-left: auto; font-size: 12px; font-variant-numeric: tabular-nums; }
.mail-title, .mail-snippet, .row-source, .followed, .conversation span:first-of-type { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.mail-title { font-size: 14px; line-height: 1.55; }
.mail-count, .followed, .row-heading .failure { font-size: 12px; }
.followed { color: var(--main-700); }
.mail-snippet, .conversation small, .mail-note, .empty-reader, .reader-tools { color: var(--color-text-secondary); }
.mail-snippet, .conversation small { font-size: 12px; line-height: 19px; }
.conversation span:first-of-type { min-width: 0; flex: 1; }
.conversation { padding-block: 9px; }
.failure { color: var(--color-error-700); }
.failure-link { margin: 3px 2px; color: var(--color-text-secondary); font-size: 12px; }
.failure-link svg:first-child { color: var(--color-error-700); }
.load-more { margin: 4px auto; }
.mail-note { margin: 16px 10px; text-align: center; line-height: 1.65; }
.mail-note button { display: inline-flex; color: var(--main-700); }
.reader-tools { gap: 6px; padding: 6px 12px; border-bottom: 1px solid var(--border-surface); }
.reader-tools > :first-child { margin-right: auto; }
.reader-tools span { padding-left: 10px; }
.reading { padding: 0 20px; outline: none; }
.split .reading { padding: 0 clamp(24px, 3vw, 48px); }
.empty-reader { justify-content: center; flex: 1; color: var(--color-text-tertiary); }
@media (prefers-reduced-motion: no-preference) {
  button { transition: background-color .14s ease, color .14s ease; }
}
</style>
