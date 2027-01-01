<template>
  <div class="kb-result-grouped-list">
    <div v-if="showSummary" class="result-summary">
      找到 {{ normalizedChunks.length }} 个相关文档片段，来自 {{ fileGroupList.length }} 个文件
    </div>

    <div class="kb-results" v-if="normalizedChunks.length > 0">
      <div v-for="fileGroup in fileGroupList" :key="fileGroup.key" class="file-group-item">
        <button
          class="file-info"
          :aria-label="`查看 ${fileGroup.filename} 的检索片段`"
          @click="openFileChunksModal(fileGroup)"
        >
          <FileText :size="15" class="file-icon" />
          <span class="file-name" :title="fileGroup.filename">{{ fileGroup.filename }}</span>
          <span class="chunk-count">{{ fileGroup.chunks.length }} 个片段</span>
        </button>
        <div class="file-actions">
          <button
            v-if="canReadDocument(fileGroup)"
            class="view-file-btn"
            @click.stop="openDocument(fileGroup)"
            title="查看完整文件"
            aria-label="查看完整文件"
          >
            <Eye :size="14" />
          </button>
        </div>
      </div>
    </div>

    <div v-else class="no-results">
      <p>未找到相关知识库内容</p>
    </div>

    <KbFileChunksModal
      v-model:open="chunksModalVisible"
      :file-group="selectedFileGroup"
      @open-document="openDocument(selectedFileGroup, $event)"
    />

    <KbDocumentModal
      v-if="selectedDocument"
      v-model:open="documentOpen"
      :document="selectedDocument"
    />
  </div>
</template>

<script setup>
import { computed, inject, ref } from 'vue'
import { FileText, Eye } from '@lucide/vue'
import KbFileChunksModal from './KbFileChunksModal.vue'
import KbDocumentModal from './KbDocumentModal.vue'
import { groupKnowledgeChunks } from '@/modules/knowledge/model/kbResultGroups.js'
import { useKnowledgeBaseStore } from '@/modules/knowledge/model/knowledgeBase'

const props = defineProps({
  chunks: {
    type: Array,
    default: () => []
  },
  showSummary: {
    type: Boolean,
    default: true
  }
})

const chunksModalVisible = ref(false)
const selectedFileKey = ref(null)
const documentOpen = ref(false)
const selectedDocument = ref(null)
const knowledgeBaseStore = useKnowledgeBaseStore()
const knowledgeEnabled = inject('knowledgeEnabled', ref(true))

const normalizedChunks = computed(() =>
  (Array.isArray(props.chunks) ? props.chunks : [])
    .filter((item) => item && typeof item === 'object' && item.content)
    .map((item) => {
      const metadata = item.metadata && typeof item.metadata === 'object' ? item.metadata : {}
      const capabilities = knowledgeBaseStore.getDocumentCapabilities(item)
      return {
        ...item,
        file_id: item.file_id || metadata.file_id || '',
        supports_document_read: knowledgeEnabled.value === true && capabilities.supports_document_read,
        supports_documents: capabilities.supports_documents,
        score: typeof item.score === 'number' ? item.score : metadata.score,
        rerank_score:
          typeof item.rerank_score === 'number' ? item.rerank_score : metadata.rerank_score,
        metadata: {
          ...metadata,
          chunk_id: metadata.chunk_id || item.id
        }
      }
    })
)

const fileGroupList = computed(() => groupKnowledgeChunks(normalizedChunks.value))
const selectedFileGroup = computed(() =>
  fileGroupList.value.find((group) => group.key === selectedFileKey.value) ?? null
)

const openFileChunksModal = (fileGroup) => {
  selectedFileKey.value = fileGroup.key
  chunksModalVisible.value = true
}

/** 读取原文需要明确的能力和文件身份，后端负责每次请求的权限校验。 */
const canReadDocument = (fileGroup) => Boolean(
  knowledgeEnabled.value === true &&
  fileGroup?.kb_id && fileGroup.file_id && fileGroup.chunks.some((chunk) => chunk.supports_document_read)
)

/** 使用命中自身的库和行号打开既有阅读器，避免同名跨库来源串用。 */
const openDocument = (fileGroup, chunk = null) => {
  if (!canReadDocument(fileGroup)) return
  selectedDocument.value = {
    kb_id: fileGroup.kb_id,
    file_id: fileGroup.file_id,
    title: fileGroup.filename,
    supports_documents: chunk?.supports_documents ?? fileGroup.chunks[0].supports_documents,
    chunk_id: chunk?.metadata?.chunk_id || '',
    start_line: chunk?.metadata?.start_line || null,
    end_line: chunk?.metadata?.end_line || null
  }
  chunksModalVisible.value = false
  documentOpen.value = true
}
</script>

<style scoped lang="less">
.kb-result-grouped-list {
  padding: 4px;
  .result-summary {
    padding: 6px 10px;
    background: var(--gray-25);
    font-size: 12px;
    color: var(--gray-700);
    border: 1px solid var(--gray-150);
    border-radius: 8px;
    margin-bottom: 6px;
  }

  .kb-results {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .file-group-item {
    border: 1px solid var(--gray-150);
    border-radius: 8px;
    background: var(--gray-0);
    padding: 6px 10px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    cursor: pointer;
    transition: all 0.15s ease;

    &:hover {
      background: var(--gray-25);
      border-color: var(--gray-200);
    }

    .file-info {
      display: flex;
      align-items: center;
      gap: 8px;
      flex: 1;
      min-width: 0;
      padding: 0;
      border: 0;
      background: transparent;
      text-align: left;
      cursor: pointer;

      &:focus-visible {
        outline: 2px solid var(--main-400);
        outline-offset: 2px;
        border-radius: 4px;
      }

      .file-icon {
        flex-shrink: 0;
        color: var(--gray-600);
      }

      .file-name {
        font-size: 13px;
        color: var(--gray-800);
        font-weight: 500;
        flex: 1;
        min-width: 0;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }

      .chunk-count {
        font-size: 11px;
        color: var(--gray-600);
        background: var(--gray-50);
        border: 1px solid var(--gray-150);
        padding: 1px 6px;
        border-radius: 10px;
        white-space: nowrap;
      }
    }

    .file-actions {
      display: flex;
      align-items: center;
      margin-left: 8px;

      .view-file-btn {
        flex-shrink: 0;
        display: flex;
        align-items: center;
        justify-content: center;
        width: 24px;
        height: 24px;
        border: none;
        background: transparent;
        border-radius: 4px;
        cursor: pointer;
        color: var(--gray-500);
        transition: all 0.15s;

        &:hover {
          background: var(--gray-100);
          color: var(--gray-700);
        }
      }
    }
  }

  .no-results {
    text-align: center;
    color: var(--gray-700);
    padding: 10px;
    font-size: 12px;
    border: 1px dashed var(--gray-200);
    border-radius: 8px;
  }
}
</style>
