<template>
  <button type="button" class="mail-card" :aria-label="`查看来自 ${letter.sender.username} 的站内信 ${letter.title}`" @click="open">
    <span class="byline">
      <Mail :size="15" aria-hidden="true" />
      <span>站内信</span>
      <bdi :title="letter.sender.uid">{{ letter.sender.username }}</bdi>
      <time :datetime="letter.created_at" :title="formatFullDateTime(letter.created_at)">{{ formatDateTime(letter.created_at, 'MM-DD HH:mm') }}</time>
      <ChevronRight :size="15" aria-hidden="true" />
    </span>
    <strong dir="auto">{{ letter.title }}</strong>
    <span class="excerpt" dir="auto">{{ letter.excerpt }}</span>
  </button>
</template>

<script setup>
import { ChevronRight, Mail } from '@lucide/vue'
import { useRouter } from 'vue-router'
import { openWorkReference } from '@/modules/session'
import { formatDateTime, formatFullDateTime } from '@/shared/lib/time'

const props = defineProps({ letter: { type: Object, required: true } })
const router = useRouter()

function open(event) {
  openWorkReference(event.currentTarget, { kind: 'inbox', id: props.letter.inbox_id }, router)
}
</script>

<style scoped>
.mail-card {
  display: grid;
  gap: 6px;
  width: min(100%, 400px);
  min-width: 0;
  margin: 8px 0;
  padding: 12px 14px;
  border: 1px solid var(--border-surface);
  border-radius: 12px;
  background: var(--bg-page);
  color: var(--color-text);
  text-align: left;
  overflow-wrap: anywhere;
  font: inherit;
  cursor: pointer;
}
.mail-card:hover { background: var(--gray-50); }
.mail-card:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
.byline, .excerpt { color: var(--color-text-secondary); }
.byline { display: flex; align-items: center; gap: 6px; min-width: 0; white-space: nowrap; font-size: 12px; }
.byline bdi { overflow: hidden; text-overflow: ellipsis; }
.byline time { margin-left: auto; }
.byline svg { flex-shrink: 0; }
strong { font-size: 15px; font-weight: 600; }
.excerpt { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; font-size: 13px; line-height: 1.6; }
</style>
