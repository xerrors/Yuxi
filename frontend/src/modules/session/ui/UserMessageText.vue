<template>
  <div :id="contentId" :class="{ 'message-preview': collapsible && !expanded }">
    <p ref="body" class="message-text">
      <template v-for="segment in segments" :key="segment.start">
        <span v-if="segment.kind === 'text'">{{ segment.text }}</span>
        <MentionToken v-else v-bind="mentionTokenProps(segment, mention)" />
      </template>
    </p>
  </div>
  <button
    v-if="collapsible"
    type="button"
    class="message-toggle"
    :aria-controls="contentId"
    :aria-expanded="expanded"
    @click="toggle"
  >
    {{ expanded ? '收起' : '显示更多' }}
    <ChevronDown :size="15" aria-hidden="true" />
  </button>
</template>

<script setup>
import { computed, ref, useId } from 'vue'
import { useElementSize } from '@vueuse/core'
import { ChevronDown } from '@lucide/vue'
import { mentionTokenProps, parseMentionText } from '../model/mention_utils'
import MentionToken from './MentionToken.vue'

const props = defineProps({
  content: { type: String, default: '' },
  mention: { type: Object, default: null }
})
const emit = defineEmits(['toggle'])
const segments = computed(() => parseMentionText(props.content))
const contentId = useId()
const expanded = ref(false)
// 测量未裁剪的正文。超过 18 行后，预览留出两行放按钮，避免折叠后气泡更高。
const body = ref(null)
const { height } = useElementSize(body, undefined, { box: 'border-box' })
const collapsible = computed(() => height.value > 18 * 24)

function toggle(event) {
  expanded.value = !expanded.value
  emit('toggle', { expanded: expanded.value, button: event.currentTarget })
}
</script>

<style scoped lang="less">
.message-preview {
  max-height: 16lh;
  overflow: clip;
}

.message-text {
  margin: 0;
  white-space: pre-line;
}

.message-toggle {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-top: 8px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  font-weight: 500;
  cursor: pointer;
  user-select: none;

  &[aria-expanded='true'] svg {
    transform: rotate(180deg);
  }

  &:hover {
    color: var(--main-700);
  }

  &:focus-visible {
    outline: 2px solid var(--main-700);
    outline-offset: 2px;
    border-radius: 4px;
  }
}
</style>
