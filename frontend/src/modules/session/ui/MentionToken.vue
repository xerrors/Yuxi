<template>
  <span v-if="reference" class="work-token" @keydown.stop>
    <button type="button" :title="label" @click.stop="openReference">
      <component :is="workIcons[reference.kind]" :size="14" aria-hidden="true" />
      <span class="mention-ref-label">{{ label }}</span>
    </button>
    <button v-if="reference.kind !== 'inbox'" type="button" :aria-label="'查看源文件 ' + label" title="查看源文件" @click.stop="openReference($event, true)">
      <FileCode2 :size="13" aria-hidden="true" />
    </button>
    <button v-if="removable" type="button" :aria-label="'移除引用 ' + label" @click.stop="emit('remove')">
      <X :size="13" aria-hidden="true" />
    </button>
  </span>
  <span v-else class="mention-ref-token" :class="`mention-ref-${type}`">
    <span class="mention-ref-icon" aria-hidden="true">
      <FileTypeIcon
        v-if="type === 'file'"
        :name="value"
        :is-dir="value.endsWith('/')"
        :size="MENTION_ICON_SIZE"
      />
      <FallbackAvatar
        v-else-if="type === 'agent'"
        :src="agent?.icon"
        :name="label"
        :seed="value"
        kind="agent"
        :size="18"
        shape="rounded"
        decorative
      />
      <component
        v-else
        :is="getMentionIconComponent(type, value, label)"
        :stroke-width="MENTION_ICON_STROKE_WIDTH"
        :size="MENTION_ICON_SIZE"
      />
    </span>
    <span class="mention-ref-label">{{ label }}</span>
  </span>
</template>

<script setup>
import FileTypeIcon from '@/shared/ui/FileTypeIcon.vue'
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'
import {
  getMentionIconComponent,
  MENTION_ICON_SIZE,
  MENTION_ICON_STROKE_WIDTH
} from '@/modules/session/model/mention_icon_utils'

import { computed } from 'vue'
import { FileCode2, Inbox, ListTodo, X } from '@lucide/vue'
import { useRouter } from 'vue-router'
import { openWorkReference, parseWorkReference } from '../model/workReference'

const router = useRouter()
const workIcons = { task: ListTodo, inbox: Inbox }
const emit = defineEmits(['remove'])
const props = defineProps({
  removable: Boolean,
  type: { type: String, required: true },
  value: { type: String, required: true },
  label: { type: String, required: true },
  agent: { type: Object, default: null }
})
const reference = computed(() => props.type === 'work' && parseWorkReference(props.value))

function openReference(event, source = false) {
  openWorkReference(event.currentTarget, { ...reference.value, source }, router)
}
</script>

<style lang="less" scoped>
.work-token {
  display: inline-flex;
  align-items: center;
  vertical-align: middle;
  max-width: min(100%, 290px);
  background: var(--gray-75, var(--gray-100));
  border-radius: 6px;
  padding: 0 3px;
  color: var(--color-text);
  line-height: 22px;
  button {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    min-width: 0;
    border: 0;
    border-radius: 4px;
    background: transparent;
    padding: 1px 4px;
    color: inherit;
    font: inherit;
    font-size: 13px;
    cursor: pointer;
    white-space: nowrap;
    &:hover { background: var(--gray-150); }
    &:focus-visible { outline: 2px solid var(--main-color); }
    &:not(:first-child), svg { flex: none; color: var(--color-text-secondary); }
  }
}

.mention-ref-token {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  max-width: min(100%, 360px);
  color: var(--main-700);
  line-height: inherit;
  vertical-align: baseline;
  white-space: nowrap;
}

.mention-ref-editable {
  user-select: all;
}

.mention-ref-icon {
  display: inline-flex;
  align-items: center;
  // 头像居中，文字继续按基线对齐，保持与后续正文一致。
  align-self: center;
  flex-shrink: 0;
  font-size: 13px;
  line-height: 1;
  margin-left: 4px;

  :deep(svg) {
    display: block;
  }
}

.mention-ref-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  line-height: inherit;
  font-weight: 500;
}
</style>
