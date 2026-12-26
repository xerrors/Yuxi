<template>
  <article class="letter" :aria-label="event.recipient ? '已发送详情' : '收件详情'">
    <header>
      <h2>{{ event.title }}</h2>
      <div class="letter-byline">
        <span v-if="contact" class="letter-contact">
          {{ event.recipient ? '发给' : '来自' }} <bdi>{{ contact.username }}</bdi><template v-if="contact.uid !== contact.username">（<bdi>{{ contact.uid }}</bdi>）</template>
        </span>
        <span v-else>{{ sourceLabel }}</span>
        <time :datetime="event.received_at" :title="formatFullDateTime(event.received_at)">{{ formatDateTime(event.received_at) }}</time>
        <span v-if="!contact" class="letter-status" :class="{ failure: event.failure_stage || event.error }">{{ executionLabel(event) }}</span>
        <span v-if="event.followed">已关注</span>
      </div>
      <div v-if="original || event.turn_id || event.sender" class="letter-actions">
        <button v-if="event.sender" class="letter-link" type="button" title="把这封信的引用放入助理输入框" @click="emit('reference', event)">
          <AtSign :size="14" />引用到对话
        </button>
        <a v-if="original" :href="original" target="_blank" rel="noopener noreferrer">查看原文 <ArrowUpRight :size="13" /></a>
        <button v-if="event.turn_id" class="letter-link trace" type="button" @click="emit('trace', event)"><ListTree :size="14" />查看处理轨迹</button>
      </div>
    </header>
    <p v-if="event.error" class="letter-warning">{{ event.error }}</p>
    <p v-if="waiting" class="letter-warning">{{ waiting }}</p>
    <details v-if="!contact && longBody && reports.length" class="letter-original">
      <summary>来信正文</summary>
      <p>{{ event.content }}</p>
    </details>
    <p v-else-if="event.content" class="mail-body">{{ event.content }}</p>
    <section v-if="correspondence?.events?.length" class="history" aria-label="往来记录">
      <h3>往来记录</h3>
      <details v-for="(mail, index) in correspondence.events" :key="mail.inbox_id" :open="index === 0">
        <summary>
          <ChevronRight :size="15" aria-hidden="true" />
          <span class="history-byline">
            <bdi>{{ mail.recipient ? '我发给 ' + mail.recipient.username : mail.sender.username }}</bdi>
            <time :datetime="mail.received_at" :title="formatFullDateTime(mail.received_at)">{{ formatDateTime(mail.received_at) }}</time>
          </span>
          <span class="history-title">{{ mail.title }}</span>
        </summary>
        <p>{{ mail.content }}</p>
        <button v-if="event.sender && mail.sender" class="letter-link" type="button" title="把这封信的引用放入助理输入框" @click="emit('reference', mail)">
          <AtSign :size="14" />引用到对话
        </button>
      </details>
      <button v-if="correspondence.next_cursor" type="button" class="letter-link" :disabled="loading" @click="emit('more', correspondence.next_cursor)">
        {{ loading ? '正在加载…' : '加载更早的往来' }}
      </button>
    </section>
    <section v-if="reports.length" aria-label="助理处理记录">
      <h3>助理处理记录</h3>
      <div v-for="(report, index) in reports" :key="index" class="report">
        <time v-if="report.created_at" :datetime="report.created_at">{{ formatDateTime(report.created_at) }}</time>
        <div v-if="rendered[index]" class="letter-reply markdown-content" v-html="rendered[index]"></div>
        <p v-else>{{ report.content || '已在对话中答复' }}</p>
      </div>
    </section>
    <section v-if="event.related?.length">
      <h3>当前关联</h3>
      <button v-for="item in event.related" :key="item.kind + item.id" class="letter-open" type="button" @click="emit('record', item)">
        <span>{{ item.title }} <ChevronRight :size="14" /></span>
        <small>{{ recordCaption(item) }}</small>
      </button>
    </section>
  </article>
</template>

<script setup>
import { computed, shallowRef, watch } from 'vue'
import { renderMarkdown } from '@/shared/lib/markdown_preview'
import { useThemeStore } from '@/shared/model/theme'
import { ArrowUpRight, AtSign, ChevronRight, ListTree } from '@lucide/vue'
import { formatDateTime, formatFullDateTime } from '@/shared/lib/time'
import { workboardStatusLabels as status } from '../model/assistantRecordResources'
import { executionLabel, waitingReason } from '../model/assistantInbox'

const props = defineProps({
  event: { type: Object, required: true }, queue: Object, sourceLabel: String, correspondence: Object, loading: Boolean
})
const emit = defineEmits(['record', 'trace', 'reference', 'more'])
const theme = useThemeStore()
const contact = computed(() => props.event.sender || props.event.recipient)
// 只有助理给本人的处理报告使用 Markdown，站内信与外部原文始终按纯文本展示。
const reports = computed(() => {
  if (contact.value || !props.event.notified) return []
  return props.event.reports || [{ content: props.event.reply }]
})
const rendered = shallowRef([])
watch([reports, () => theme.isDark], async ([items, dark], _, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  rendered.value = []
  if (!items.length) return
  const options = { theme: dark ? 'github-dark' : 'github-light' }
  const html = await Promise.all(items.map(item => item.content ? renderMarkdown(item.content, options) : ''))
  if (active) rendered.value = html
}, { immediate: true })
const waiting = computed(() => waitingReason(props.event, props.queue))
const longBody = computed(() => props.event.content?.length > 440 || props.event.content?.split('\n').length > 9)
const original = computed(() => props.event.source === 'github' && props.event.source_url?.startsWith('https://github.com/') && props.event.source_url)

/** 已结束的事项不再提示下一步。 */
function recordCaption(item) {
  const next = ['done', 'cancelled'].includes(item.status) ? '' : item.next
  return [status[item.status] || item.status, next].filter(Boolean).join(' · ')
}
</script>

<style scoped>
.letter { max-width: 720px; margin: 0 auto; padding: 20px 0 32px; overflow-wrap: anywhere; font-size: 14px; color: var(--color-text); }
.letter-byline, .letter-actions, .letter-link, .letter a, .letter-open span, .history-byline { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.letter h2, .letter h3 { font: inherit; margin: 0; line-height: 1.5; color: inherit; }
.letter h2 { font-size: 17px; }
.letter-byline { margin-top: 8px; gap: 4px 12px; }
.letter-contact { color: var(--color-text); font-size: 13px; }
.letter-actions { margin-top: 6px; gap: 14px; }
.letter-byline, .letter-open small, .letter time { color: var(--color-text-secondary); font-size: 12px; line-height: 1.65; }
.letter time { white-space: nowrap; font-variant-numeric: tabular-nums; }
.letter p { margin: 0; white-space: pre-wrap; line-height: 1.8; }
.letter p.mail-body, .letter-original { margin-top: 18px; }
.letter-original summary { width: fit-content; color: var(--color-text-secondary); cursor: pointer; font-size: 13px; }
.letter-original p { padding-top: 8px; }
.letter p.letter-warning { margin-top: 12px; color: var(--color-warning-900); }
.letter section { margin-top: 26px; border-top: 1px solid var(--border-surface); padding-top: 14px; }
.letter h3 { margin-bottom: 8px; font-size: 13px; color: var(--color-text-secondary); }
.letter-open, .letter-link { font: inherit; background: transparent; color: inherit; border: 0; border-radius: var(--radius-control); cursor: pointer; text-align: left; }
.letter-open { display: block; width: 100%; padding: 6px 8px; margin-left: -8px; line-height: 1.6; }
.letter-open span { gap: 4px; }
.letter-link, .letter a { font-size: 13px; color: var(--main-700); gap: 5px; min-height: 26px; padding: 3px 0; }
.letter-link:disabled { opacity: .5; cursor: default; }
.letter-open:hover, .history summary:hover { background: var(--gray-50); }
.letter-link:hover { text-decoration: underline; }
.history details + details { border-top: 1px solid var(--border-surface); }
.history summary { display: grid; grid-template-columns: 15px minmax(0, 1fr); gap: 4px 6px; padding: 9px 0; border-radius: var(--radius-control); cursor: pointer; list-style: none; }
.history summary::-webkit-details-marker { display: none; }
.history summary svg { color: var(--color-text-secondary); margin-top: 3px; }
.history details[open] summary svg { transform: rotate(90deg); }
.history-byline { justify-content: space-between; gap: 4px 8px; line-height: 21px; font-size: 13px; }
.history-byline bdi { flex: 1; min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.history-title { grid-column: 2; line-height: 1.5; }
.history details:not([open]) .history-title { white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
.history details p { margin: 0 0 14px 21px; }
.history details .letter-link { margin: -6px 0 12px 21px; }
.report + .report { margin-top: 14px; }
.report time { display: block; margin-bottom: 4px; }
.letter-reply { font-size: 14px; line-height: 1.75; overflow-x: auto; }
.letter-reply :deep(p) { margin: 0 0 10px; line-height: inherit; }
.letter-reply :deep(> :last-child) { margin-bottom: 0; }
.letter-reply :deep(img) { max-width: 100%; }
.letter-actions .trace { color: var(--color-text-secondary); }
.failure { color: var(--color-error-700); }
.letter :is(button, summary):focus-visible { outline: 2px solid var(--main-color); }
</style>
