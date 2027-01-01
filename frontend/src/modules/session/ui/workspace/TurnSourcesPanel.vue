<template>
  <div class="turn-sources-panel">
    <div v-if="entryLoading" class="sources-state">正在加载来源...</div>
    <div v-else-if="entryError" class="sources-state sources-error" role="alert">
      <span>{{ entryError }}</span>
      <button type="button" @click="loadEntry">重试</button>
    </div>
    <div v-else-if="!displayedSources.knowledgeChunks.length && !displayedSources.webSources.length" class="sources-state">
      当前回答没有可展示的来源
    </div>
    <KnowledgeSourceSection v-else-if="displayedSources.knowledgeChunks.length" :chunks="displayedSources.knowledgeChunks" />
    <WebSearchSourceSection v-if="displayedSources.webSources.length" :sources="displayedSources.webSources" />
  </div>
</template>

<script setup>
import { computed } from 'vue'
import KnowledgeSourceSection from '@/modules/agents/ui/KnowledgeSourceSection.vue'
import WebSearchSourceSection from '@/modules/agents/ui/WebSearchSourceSection.vue'
import { useTurnSources } from '@/modules/session/model/turnReferences'

const props = defineProps({
  threadId: { type: String, default: '' },
  turnId: { type: String, default: '' },
  // 旧消息的工具摘录和网页来源。
  sources: { type: Object, default: () => ({ knowledgeChunks: [], webSources: [] }) },
  active: { type: Boolean, default: false }
})

const { entry, loadEntry, displayedSources } = useTurnSources(props, { refreshKnowledge: true })
const entryLoading = computed(() => Boolean(entry.value?.loading))
const entryError = computed(() =>
  entry.value?.loaded && !entry.value?.available ? '' : entry.value?.error || ''
)
</script>

<style lang="less" scoped>
.turn-sources-panel {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 10px 12px;
  overflow-y: auto;
  scrollbar-width: thin;
}

.sources-state {
  padding: 24px 8px;
  color: var(--gray-500);
  font-size: 13px;
  text-align: center;
}

.sources-error {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--color-error-700);

  button {
    border: 0;
    background: transparent;
    color: var(--main-color);
    cursor: pointer;
  }
}
</style>
