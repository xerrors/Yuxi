<template>
  <div class="query-section">
    <div class="query-section-layout" :class="{ 'has-preview': selectedChunk }">
      <!-- 主内容区域 -->
      <div class="query-main">
        <div class="query-input-container">
          <div class="search-input-wrapper">
            <a-textarea
              v-model:value="queryText"
              placeholder="输入查询内容..."
              :auto-size="{ minRows: 2, maxRows: 6 }"
              class="search-textarea"
              @press-enter.prevent="onQuery"
            />
            <div class="search-actions">
              <span class="query-hint">Enter 检索知识库内容</span>
              <div style="display: flex; gap: 12px; align-items: center">
                <a-tooltip :title="showRawData ? '切换至格式化显示' : '切换至原始数据'">
                  <a-button
                    type="text"
                    shape="circle"
                    @click="showRawData = !showRawData"
                    class="format-toggle-btn"
                    :class="{ active: showRawData }"
                  >
                    <template #icon><Braces :size="18" /></template>
                  </a-button>
                </a-tooltip>
                <a-button
                  @click="onQuery"
                  :loading="searchLoading"
                  class="search-button lucide-icon-btn"
                  type="primary"
                  :disabled="!queryText.trim()"
                  :icon="h(SearchOutlined, { size: 18 })"
                  aria-label="检索知识库"
                  shape="circle"
                />
              </div>
            </div>
          </div>
        </div>

        <div v-if="queryError" class="query-error" role="alert">
          <div class="query-error-body">
            <span class="query-error-title">检索失败</span>
            <p class="query-error-message">{{ queryError }}</p>
          </div>
          <a-button size="small" type="primary" ghost @click="onQuery">重试</a-button>
        </div>

        <div class="query-results" v-if="queryResult">
          <!-- 原始数据显示 -->
          <div v-if="showRawData" class="result-raw">
            <pre>{{ JSON.stringify(queryResult, null, 2) }}</pre>
          </div>

          <!-- 格式化显示 -->
          <div v-else>
            <div v-if="typeof queryResult === 'string'" class="result-text">
              {{ queryResult }}
            </div>

            <!-- Milvus 返回列表格式 -->
            <div v-else-if="Array.isArray(queryResult)" class="result-list">
              <div v-if="queryResult.length === 0" class="no-results">
                <p>未找到相关结果，请尝试更换关键词。</p>
              </div>
              <div v-else>
                <div class="result-summary">
                  <span>{{ queryResult.length }} 个{{ store.knowledgeBase?.kb_type === 'feishu' ? '相关文档' : '相关片段' }}</span>
                  <a-button
                    type="text"
                    size="small"
                    class="clear-results-btn"
                    @click="clearQueryResult"
                  >
                    清空
                  </a-button>
                </div>
                <QueryResultChunk
                  v-for="(chunk, index) in queryResult"
                  :key="chunk.metadata?.chunk_id || index"
                  :chunk="chunk"
                  :index="index"
                  :selected="selectedChunk === chunk"
                  @select="selectChunk"
                />
              </div>
            </div>

            <!-- 其他格式（降级处理） -->
            <div v-else class="result-unknown">
              <pre>{{ JSON.stringify(queryResult, null, 2) }}</pre>
            </div>
          </div>
          <!-- 关闭格式化显示的div -->
        </div>

        <div v-else-if="showQuerySuggestions" class="query-suggestions">
          <div v-if="questionAction" class="suggestions-loading">
            <a-spin size="small" />
            <span>{{ questionAction === 'load' ? '正在加载示例问题...' : '正在生成示例问题...' }}</span>
          </div>

          <div v-else-if="visibleQueryExamples.length" class="suggestions-list">
            <div class="suggestions-title">示例问题</div>
            <button
              v-for="(example, index) in visibleQueryExamples"
              :key="`${index}-${example}`"
              type="button"
              class="suggestion-row"
              @click="useQueryExample(example)"
            >
              <SearchOutlined class="suggestion-icon" />
              <span class="suggestion-text">{{ example }}</span>
            </button>
            <button
              v-if="canGenerateQuestions"
              type="button"
              class="suggestion-row"
              @click="requestQuestions('manual')"
            >
              <RefreshCw class="suggestion-icon" />
              <span class="suggestion-text">重新生成</span>
            </button>
          </div>

          <div v-else-if="canGenerateQuestions" class="suggestions-empty">
            <button class="suggestion-row" @click="requestQuestions('manual')">
              <RefreshCw class="suggestion-icon" />
              <span class="suggestion-text">生成示例问题</span>
            </button>
          </div>
          <div v-else class="suggestions-empty">
            <span class="suggestion-text">暂无示例问题</span>
          </div>
        </div>
      </div>
      <aside v-if="selectedChunk" class="query-document-preview" aria-label="命中片段原文">
        <ExternalDocumentReader
          v-if="store.knowledgeBase?.supports_document_read && !store.knowledgeBase?.supports_documents"
          :kb-id="store.knowledgeBase.kb_id"
          :file-id="selectedChunk.metadata.file_id"
          :title="selectedChunk.metadata.source"
          @close="selectedChunk = null"
        />
        <FileDetailModal
          v-else
          :key="`${store.knowledgeBase.kb_id}:${selectedChunk.metadata.file_id}`"
          embedded
          :open="true"
          :kb-id="store.knowledgeBase.kb_id"
          :file-id="selectedChunk.metadata.file_id"
          :chunk-id="selectedChunk.metadata.chunk_id || ''"
          :start-line="selectedChunk.metadata.start_line"
          :end-line="selectedChunk.metadata.end_line"
          @update:open="selectedChunk = null"
        />
      </aside>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onBeforeUnmount, watch, h } from 'vue'
import { useKnowledgeBaseStore } from '@/modules/knowledge/model/knowledgeBase'
import { message } from 'ant-design-vue'
import { queryApi } from '@/apis/knowledge_api'
import { resolveApiErrorMessage } from '@/apis/base'
import { Braces, RefreshCw, Search as SearchOutlined } from '@lucide/vue'
import QueryResultChunk from '@/modules/knowledge/ui/QueryResultChunk.vue'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'
import ExternalDocumentReader from '@/modules/knowledge/ui/ExternalDocumentReader.vue'

const FileDetailModal = createAsyncPanel(() => import('./FileDetailModal.vue'))
const store = useKnowledgeBaseStore()
const MAX_VISIBLE_EXAMPLES = 10

const searchLoading = computed(() => store.state.searchLoading)
const queryResult = ref('')
const queryError = ref('')
const selectedChunk = ref(null)
let queryRequest = 0

/** 打开命中片段所属文件，旧 Chunk 仍可打开完整原文。 */
const selectChunk = (chunk) => {
  if (chunk.metadata?.file_id) selectedChunk.value = chunk
}
const showRawData = ref(false)
const showQuerySuggestions = computed(() => !searchLoading.value && !queryResult.value)

// 示例问题生成属于写操作，仅对拥有管理权限（非只读权限）的知识库开放
const canGenerateQuestions = computed(
  () => store.knowledgeBase?.can_manage === true && store.knowledgeBase?.kb_type !== 'feishu'
)

// 查询测试
const queryText = ref('')

// 示例问题相关
const visibleQueryExamples = ref([])
const questionAction = ref('')
let questionRequest = 0
let generateAgain = false

const updateQueryExamples = (questions = []) => {
  const shuffledQuestions = [...questions]
  for (let index = shuffledQuestions.length - 1; index > 0; index--) {
    const targetIndex = Math.floor(Math.random() * (index + 1))
    const currentQuestion = shuffledQuestions[index]
    shuffledQuestions[index] = shuffledQuestions[targetIndex]
    shuffledQuestions[targetIndex] = currentQuestion
  }
  visibleQueryExamples.value = shuffledQuestions.slice(0, MAX_VISIBLE_EXAMPLES)
}

// 生成的结果优先于较早发出的读取。切库或清空时，旧请求也不能覆盖当前问题。
const requestQuestions = async (action) => {
  const kbId = store.knowledgeBase?.kb_id
  const generate = action !== 'load'
  if (!kbId || (generate && !canGenerateQuestions.value)) return
  if (action === 'auto' && !store.knowledgeBase.additional_params?.auto_generate_questions) return
  if (questionAction.value === 'manual' || questionAction.value === 'auto') {
    // 多次文件变更只排一次补生成，不能让旧文件集的结果成为最后一次结果。
    if (action === 'auto') generateAgain = true
    return
  }
  const request = ++questionRequest
  questionAction.value = action
  try {
    const data = generate
      ? await queryApi.generateSampleQuestions(kbId, MAX_VISIBLE_EXAMPLES)
      : await queryApi.getSampleQuestions(kbId)
    if (request !== questionRequest) return
    if (data.questions?.length) {
      updateQueryExamples(data.questions)
      if (action === 'manual') message.success(`成功生成 ${data.questions.length} 个测试问题`)
    } else if (!generate) {
      updateQueryExamples()
    }
  } catch (error) {
    if (request !== questionRequest) return
    if (!generate && (error.status === 404 || /404|还没有生成/.test(error.message))) {
      updateQueryExamples()
    } else if (action === 'manual') {
      const fallback = typeof error === 'string' ? error : error.detail || '请稍后重试'
      message.error(`生成失败 ${resolveApiErrorMessage(error, fallback)}`)
    } else {
      console.error(error)
    }
  } finally {
    if (request === questionRequest) {
      questionAction.value = ''
      if (generateAgain) {
        generateAgain = false
        void requestQuestions('auto')
      }
    }
  }
}

const clearQuestions = () => {
  questionRequest++
  generateAgain = false
  questionAction.value = ''
  visibleQueryExamples.value = []
}

const useQueryExample = (example) => {
  queryText.value = example
  onQuery()
}

const clearQueryResult = () => {
  queryRequest += 1
  store.state.searchLoading = false
  selectedChunk.value = null
  queryResult.value = ''
  queryError.value = ''
}

watch(
  () => store.knowledgeBase?.kb_id,
  (kbId) => {
    clearQueryResult()
    clearQuestions()
    if (kbId) void requestQuestions('load')
  },
  { immediate: true }
)

// 文件数连续变化只处理最后一次。切换知识库或离开页面时由 Vue 取消定时器。
watch(
  [() => store.knowledgeBase?.kb_id, () => Number(store.knowledgeBase?.stats?.file_count || 0)],
  ([kbId, count], [previousId], onCleanup) => {
    if (!kbId || kbId !== previousId) return
    if (!count) {
      clearQuestions()
      return
    }
    if (!canGenerateQuestions.value || !store.knowledgeBase.additional_params?.auto_generate_questions) return
    const timer = setTimeout(() => requestQuestions('auto'), 3000)
    onCleanup(() => {
      clearTimeout(timer)
      generateAgain = false
    })
  }
)

onBeforeUnmount(() => {
  clearQueryResult()
  clearQuestions()
})

const onQuery = async () => {
  if (!queryText.value.trim()) {
    message.error('请输入查询内容')
    return
  }

  clearQueryResult()
  const requestId = queryRequest
  store.state.searchLoading = true

  try {
    const data = await queryApi.queryTest(store.knowledgeBase.kb_id, queryText.value.trim())
    if (requestId !== queryRequest) return
    // 生产检索把评分与来源放在 metadata，投影到检索测试已有的展示字段。
    queryResult.value = Array.isArray(data) ? data.map((chunk) => {
      const metadata = chunk.metadata || {}
      return {
        ...chunk,
        score: chunk.score ?? metadata.score,
        score_type: chunk.score_type ?? metadata.score_type,
        rerank_score: chunk.rerank_score ?? metadata.rerank_score,
        highlights: chunk.highlights ?? metadata.highlights,
        metadata: {
          ...metadata,
          file_id: chunk.file_id || metadata.file_id,
          chunk_id: chunk.id || metadata.chunk_id
        }
      }
    }) : data
  } catch (error) {
    if (requestId !== queryRequest) return
    console.error(error)
    // toast 只做即时提醒；错误原因留在结果区，避免错过提示后无从得知失败原因。
    const reason = error?.message || '未知错误'
    message.error(reason)
    queryError.value = reason
    queryResult.value = ''
  } finally {
    if (requestId === queryRequest) store.state.searchLoading = false
  }
}

</script>

<style scoped lang="less">
.query-section {
  height: 100%;
  display: flex;
  flex-direction: column;
}

.query-section-layout {
  display: flex;
  gap: 20px;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  justify-content: center;
}

.query-document-preview {
  flex: 1;
  min-width: 0;
  min-height: 0;
}

.has-preview .query-main {
  max-width: none;
}

@media (max-width: 900px) {
  .query-section-layout.has-preview {
    flex-direction: column;
    overflow-y: auto;
  }
  .has-preview .query-main {
    flex: none;
    max-height: 60vh;
  }
  .query-document-preview {
    flex: none;
    height: 60vh;
  }
}

// 主内容区域
.query-main {
  flex: 1;
  width: 100%;
  max-width: 800px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  min-width: 0;
  max-height: 100%;
}

.query-input-container {
  padding-bottom: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.search-input-wrapper {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px 16px 8px;
  border-radius: 16px;
  border: 1px solid var(--gray-200);
  background-color: var(--gray-0);
  box-shadow: 0 1px 3px var(--shadow-1);
  transition:
    border-color 0.5s ease,
    box-shadow 0.5s ease;

  &:hover {
    border-color: var(--main-400);
    box-shadow: 0 4px 12px var(--shadow-2);
  }

  :deep(.ant-input) {
    border-radius: 8px;
    background-color: var(--gray-0);
    color: var(--gray-1000);
    outline: none;
    border: none;
    box-shadow: none;
    padding: 0;
    transition:
      border-color 0.3s ease,
      box-shadow 0.3s ease;

    &:focus {
      outline: none;
      border: none;
    }

    &::placeholder {
      color: var(--gray-500);
    }
  }
}

:global(:root.dark .query-section .search-input-wrapper) {
  background: var(--gray-30);
  border-color: transparent;
  box-shadow: none;
  transition: background-color 0.15s ease;
}

:global(:root.dark .query-section .search-input-wrapper:hover) {
  background: var(--gray-40);
  border-color: transparent;
  box-shadow: none;
}

:global(:root.dark .query-section .search-input-wrapper:focus-within) {
  background: var(--gray-50);
}

:global(:root.dark .query-section .search-input-wrapper .ant-input) {
  background: transparent;
}

:global(:root.dark .query-section .search-button.ant-btn-icon-only) {
  background: var(--gray-1000);
  border-color: transparent;
  color: var(--bg-page);
  box-shadow: none;
  transform: none;
}

:global(:root.dark .query-section .search-button.ant-btn-icon-only:hover:not(:disabled)) {
  background: var(--gray-800);
}

:global(:root.dark .query-section .search-button.ant-btn-icon-only:focus-visible) {
  outline: 2px solid var(--gray-400);
  outline-offset: 3px;
}

.search-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.search-button {
  width: 32px;
  min-width: 32px;
  height: 32px;
  padding: 0;
  background-color: var(--main-color);
  border-color: var(--main-color);
  box-shadow: 0 2px 4px var(--shadow-3);
  transition: all 0.2s ease;

  &:hover {
    background-color: var(--main-bright);
    border-color: var(--main-bright);
    box-shadow: 0 4px 8px rgba(1, 136, 166, 0.25);
    transform: translateY(-1px);
  }

  &:disabled {
    opacity: 0.5;
    color: var(--gray-0);
    cursor: not-allowed;
    box-shadow: none;
    transform: none;
  }
}

.format-toggle-btn {
  color: var(--gray-500);
  display: flex;
  align-items: center;
  justify-content: center;
  transition: all 0.3s ease;

  &:hover {
    color: var(--main-color);
    background-color: var(--main-50);
  }

  &.active {
    color: var(--main-color);
    background-color: var(--main-50);
  }
}

.query-error {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin: 16px 0 0;
  padding: 12px 14px;
  border: 1px solid var(--color-error-200, #f3c2c2);
  border-radius: 8px;
  background: var(--color-error-50, #fdf3f3);

  .query-error-body {
    min-width: 0;
  }

  .query-error-title {
    color: var(--color-error-700);
    font-size: 13px;
    font-weight: 600;
  }

  .query-error-message {
    margin: 4px 0 0;
    color: var(--color-text-secondary);
    font-size: 12px;
    line-height: 1.5;
    word-break: break-word;
  }
}

.query-results {
  flex: 1;
  overflow-y: auto;
  min-height: 0;

  .result-raw {
    padding: 16px;
    background-color: var(--gray-50);
    border: 1px solid var(--gray-200);
    border-radius: 6px;
    overflow-x: auto;

    pre {
      margin: 0;
      font-family: 'Monaco', 'Menlo', 'Ubuntu Mono', monospace;
      font-size: 12px;
      line-height: 1.5;
      color: var(--gray-1000);
      white-space: pre-wrap;
      word-break: break-word;
    }
  }

  .result-text {
    padding: 16px;
    white-space: pre-wrap;
    word-break: break-word;
    line-height: 1.6;
    color: var(--gray-1000);
  }

  .result-list {
    // padding: 16px;

    .no-results {
      text-align: center;
      padding: 32px;
      color: var(--gray-500);
    }

    .result-summary {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 12px;
      padding: 2px 0;
      color: var(--color-text-secondary);
      font-size: 12px;
      span {
        font-weight: 500;
      }
    }

    .clear-results-btn {
      flex: 0 0 auto;
      color: var(--color-text-secondary);

      &:hover {
        color: var(--gray-900);
        background-color: var(--gray-100);
      }
    }
  }

  .result-unknown {
    padding: 16px;

    pre {
      background-color: var(--gray-0);
      border: 1px solid var(--gray-200);
      padding: 12px;
      border-radius: 4px;
      overflow-x: auto;
      font-size: 12px;
      color: var(--gray-1000);
    }
  }
}

.query-hint {
  font-size: 12px;
  color: var(--gray-500);
  line-height: 24px;
}

.query-suggestions {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 0 16px;
}

.suggestions-loading,
.suggestions-empty {
  min-height: 72px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--gray-500);
  font-size: 13px;
}

.suggestions-loading {
  gap: 6px;
}

.suggestions-list {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 12px;
}

.suggestions-title {
  padding: 0 2px;
  color: var(--gray-600);
  font-size: 12px;
  font-weight: 600;
  line-height: 20px;
}

.suggestion-row {
  width: fit-content;
  max-width: 100%;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 16px;
  border: none;
  border-radius: 30px;
  background-color: var(--gray-0);
  color: var(--gray-800);
  text-align: left;
  cursor: pointer;
  transition:
    background-color 0.2s ease,
    box-shadow 0.2s ease;

  &:hover {
    box-shadow: 0 2px 8px var(--shadow-1);

    .suggestion-icon {
      color: var(--main-800);
      opacity: 1;
    }
  }

  &:active {
    background-color: var(--main-50);
  }

  &:focus-visible {
    outline: 2px solid var(--main-300);
    outline-offset: 2px;
  }
}

.suggestion-text {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  line-height: 1.5;
  word-break: break-word;
}

.suggestion-icon {
  flex: 0 0 auto;
  color: var(--main-color);
  font-size: 14px;
  width: 14px;
  height: 14px;
  opacity: 0.82;
  transition:
    color 0.2s ease,
    opacity 0.2s ease;
}

@media (max-width: 767px) {
  .query-hint {
    display: none;
  }

  .suggestion-row {
    align-items: flex-start;
  }

  .suggestion-icon {
    margin-top: 3px;
  }
}
</style>
