<template>
  <BaseToolCall :tool-call="toolCall" :hide-params="true">
    <template #header>
      <div class="sep-header">
        <span class="note">{{ getToolName(toolId) }}</span>
        <span class="separator" v-if="resourceName">|</span>
        <span class="description" v-if="resourceName">知识库: {{ resourceName }}</span>
        <span class="separator" v-if="fileId">|</span>
        <span class="description" v-if="fileId">文件: {{ fileId }}</span>
        <span class="tag" v-if="detail" :title="isFind ? patterns.join(', ') : undefined">{{ detail }}</span>
      </div>
    </template>

    <template #result="{ resultContent }">
      <KbDocumentPreview :content="resultContent" :mode="isFind ? 'find' : 'open'" />
    </template>
  </BaseToolCall>
</template>

<script setup>
import { computed } from 'vue'
import BaseToolCall from '../BaseToolCall.vue'
import KbDocumentPreview from './KbDocumentPreview.vue'
import { useKnowledgeBaseStore } from '@/modules/knowledge'
import { getToolCallId, getToolName, parseToolCallArgs } from '../toolRegistry'

const props = defineProps({ toolCall: { type: Object, required: true } })
const knowledgeBaseStore = useKnowledgeBaseStore()
const toolId = computed(() => getToolCallId(props.toolCall))
const isFind = computed(() => toolId.value === 'find_kb_document')
const args = computed(() => parseToolCallArgs(props.toolCall))
const resourceName = computed(() => knowledgeBaseStore.getKnowledgeBaseNameById(args.value.kb_id))
const fileId = computed(() => args.value.file_id || '')
const patterns = computed(() => (Array.isArray(args.value.patterns) ? args.value.patterns : []))
const detail = computed(() => {
  if (isFind.value) {
    const words = patterns.value.slice(0, 3).join(', ')
    return patterns.value.length > 3 ? `${words}...` : words
  }
  if (args.value.line) return `Line ${args.value.line}`
  if (args.value.offset !== undefined) return `Offset ${args.value.offset}`
  return ''
})
</script>
