<template>
  <div class="answer-content" :class="{ 'is-formatting': awaitingFormat }">
    <template v-if="awaitingFormat">
      <details v-if="hasWidgetFence">
        <summary>查看回答原文</summary>
        <div class="answer-text-fallback">{{ content }}</div>
      </details>
      <div v-else class="answer-text-fallback">{{ content }}</div>
    </template>
    <MarkdownPreview
      :content="content"
      :references="citations"
      widgets
      :streaming="streaming"
      :widgets-disabled="widgetsDisabled"
      :widget-action="widgetAction"
      :widget-image-loader="widgetImageLoader"
      code-copy
      class="message-md"
      @rendered="formattedContent = $event"
      @open-reference="openReference"
    />
  </div>
  <a-modal v-model:open="snippetOpen" :title="selected?.source.title" :footer="null">
    <p class="reference-quote">{{ selected?.quote }}</p>
    <p class="reference-location-notice">此来源暂不支持原文行定位。</p>
  </a-modal>
  <a-modal v-model:open="fileOpen" :footer="null" :width="900" :title="selected?.source.title" destroy-on-close>
    <ExternalDocumentReader
      v-if="fileOpen && selected?.source.file_id"
      :kb-id="selected.source.kb_id"
      :file-id="selected.source.file_id"
      :title="selected.source.title"
      :start-line="selected.source_start_line"
      :end-line="selected.source_end_line"
      @close="fileOpen = false"
    />
  </a-modal>
</template>

<script setup>
import { computed, defineAsyncComponent, h, ref, watch } from 'vue'
import { threadApi } from '@/apis/agent_api'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'
import { useTurnReferencesStore } from '@/modules/session/model/turnReferences'

defineOptions({
  components: {
    MarkdownPreview: defineAsyncComponent({
      loader: () => import('@/modules/workspace/ui/MarkdownPreview.vue'),
      timeout: 30000,
      errorComponent: { render: () => h('p', { class: 'answer-format-error', role: 'status' }, '排版加载失败，请查看原文') }
    }),
    ExternalDocumentReader: createAsyncPanel(
      () => import('@/modules/knowledge/ui/ExternalDocumentReader.vue')
    )
  }
})

const props = defineProps({
  streaming: Boolean,
  widgetsDisabled: Boolean,
  widgetAction: { type: Function, default: null },
  content: { type: String, default: '' },
  threadId: { type: String, default: '' },
  message: { type: Object, required: true }
})
const widgetImageLoader = computed(() => {
  const threadId = props.threadId
  return threadId ? (path) => threadApi.previewThreadArtifact(threadId, path) : null
})
const store = useTurnReferencesStore()
const formattedContent = ref('')
const hasWidgetFence = computed(() => /^ {0,3}(`{3,}|~{3,})[ \t]*widget\s*$/m.test(props.content))
// 追加正文期间保留已完成的图文，避免每次等待高亮时闪回整段 JSX。
const awaitingFormat = computed(() =>
  !formattedContent.value || !props.content.startsWith(formattedContent.value)
)
const selected = ref(null)
const snippetOpen = ref(false)
const fileOpen = ref(false)
const visibleReferences = computed(() => {
  if (!props.threadId || !props.message.turn_id || props.message.phase !== 'final_answer') return null
  const entry = store.getEntry(props.threadId, props.message.turn_id)
  return entry.visible ? entry.references : null
})
const citations = computed(() => {
  const references = visibleReferences.value
  if (!references) return []
  const byId = new Map(references.sources.map((source) => [source.id, source]))
  return references.citations.flatMap((citation) => {
    const resolved = byId.get(citation.source_id)
    return resolved ? [{ ...citation, source: resolved }] : []
  })
})

function closeReference() {
  selected.value = null
  snippetOpen.value = false
  fileOpen.value = false
}

// 后续流式输出会重建历史消息对象。只有正文或可见标注变化才关闭弹窗。
watch([visibleReferences, () => props.content], closeReference, { flush: 'sync' })

function openReference(citation) {
  closeReference()
  if (citation.source.kind === 'web') {
    const url = new URL(citation.source.url)
    if (['http:', 'https:'].includes(url.protocol)) window.open(url.href, '_blank', 'noopener,noreferrer')
    return
  }
  selected.value = citation
  if (citation.source.supports_document_read && citation.source.file_id) fileOpen.value = true
  else snippetOpen.value = true
}
</script>

<style scoped lang="less">
.answer-text-fallback {
  margin: 8px 0;
  line-height: 1.75;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.answer-content.is-formatting :deep(.yk-markdown-preview) { display: none; }
.answer-format-error { color: var(--color-text-secondary); font-size: 12px; }
.reference-quote { white-space: pre-wrap; }
.reference-location-notice { color: var(--gray-600); font-size: 12px; }
</style>
