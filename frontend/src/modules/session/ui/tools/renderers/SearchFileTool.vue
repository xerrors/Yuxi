<template>
  <BaseToolCall :tool-call="toolCall" :hide-params="true">
    <template #header>
      <div class="sep-header">
        <span class="note">搜索知识库文件</span>
        <span class="separator" v-if="kbNameLabel">|</span>
        <span class="description" v-if="kbNameLabel">知识库: {{ kbNameLabel }}</span>
        <span class="separator" v-if="queryLabel">|</span>
        <span class="description" v-if="queryLabel">{{ queryLabel }}</span>
      </div>
    </template>

    <template #result="{ resultContent }">
      <ToolResultContent v-if="!files" :content="resultContent" />
      <div v-else class="search-file-result">
        <div class="result-count">
          共 {{ result.total ?? files.length }} 个文件<span
            v-if="result.has_more"
            class="more-hint"
            >（仅展示前 {{ files.length }} 个）</span
          >
        </div>
        <div v-if="files.length" class="file-list">
          <button
            v-for="file in files"
            :key="`${file.kb_id}:${file.file_id}`"
            type="button"
            class="file-item"
            :disabled="!canReadDocument(file)"
            @click="openDocument(file)"
          >
            <FileText class="file-icon" :size="12" />
            <span class="file-name" :title="file.title">{{ file.title }}</span>
            <span v-if="!canReadDocument(file)" class="unavailable">原文不可读</span>
          </button>
        </div>
        <div v-else class="empty-result">未找到匹配的文件</div>
      </div>
      <KbDocumentModal v-if="selectedDocument" v-model:open="modalOpen" :document="selectedDocument" />
    </template>
  </BaseToolCall>
</template>

<script setup>
import { computed, inject, ref } from 'vue'
import { FileText } from '@lucide/vue'
import BaseToolCall from '../BaseToolCall.vue'
import ToolResultContent from '../ToolResultContent.vue'
import { useKnowledgeBaseStore } from '@/modules/knowledge'
import KbDocumentModal from '@/modules/knowledge/ui/KbDocumentModal.vue'
import { parseToolCallArgs } from '../toolRegistry'
import { getToolCallResultContent, unwrapToolResultContent } from '@/modules/session/model/toolCallProjection'

const props = defineProps({
  toolCall: {
    type: Object,
    required: true
  }
})

const args = computed(() => parseToolCallArgs(props.toolCall))

const kbNameLabel = computed(() => args.value.kb_name || '')
const queryLabel = computed(() => args.value.query || '')

const modalOpen = ref(false)
const selectedDocument = ref(null)
const knowledgeBaseStore = useKnowledgeBaseStore()
const knowledgeEnabled = inject('knowledgeEnabled', ref(true))

const result = computed(() => unwrapToolResultContent(getToolCallResultContent(props.toolCall)))
const files = computed(() => {
  const hits = result.value?.files
  if (!Array.isArray(hits) || hits.some((file) => typeof file?.filename !== 'string')) return null
  return hits.map((file) => {
    const kb_id = file.kb_id || args.value.kb_id
    return {
      kb_id,
      file_id: file.file_id,
      title: file.filename,
      ...knowledgeBaseStore.getDocumentCapabilities({ ...file, kb_id })
    }
  })
})

// 等待部署开关确认。目录尚未加载时，允许发起只读请求，由服务端核对当前权限。
const canReadDocument = (file) => Boolean(
  knowledgeEnabled.value === true && file.kb_id && file.file_id && file.supports_document_read !== false
)

const openDocument = (file) => {
  if (!canReadDocument(file)) return
  selectedDocument.value = file
  modalOpen.value = true
}
</script>

<style scoped lang="less">
.search-file-result {
  background: var(--gray-0);
  border-radius: 8px;
  padding: 8px;

  .result-count {
    font-size: 11px;
    color: var(--gray-600);
    margin-bottom: 8px;

    .more-hint {
      color: var(--gray-500);
    }
  }

  .file-list {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .file-item {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 4px 8px;
    border: 0;
    text-align: left;
    background: var(--gray-10);
    border-radius: 4px;
    cursor: pointer;
    transition: background 0.15s;

    &:enabled:hover {
      background: var(--gray-50);
    }

    &:disabled {
      cursor: default;
    }

    .unavailable {
      flex-shrink: 0;
      font-size: 12px;
      color: var(--gray-600);
    }

    .file-icon {
      flex-shrink: 0;
      color: var(--gray-500);
    }

    .file-name {
      font-size: 12px;
      color: var(--gray-700);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
  }

  .empty-result {
    font-size: 12px;
    color: var(--gray-600);
    padding: 4px 0;
  }
}
</style>
