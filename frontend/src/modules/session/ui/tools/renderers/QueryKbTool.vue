<template>
  <BaseToolCall :tool-call="toolCall" :hide-params="true">
    <template #header>
      <div class="sep-header">
        <span class="note">搜索知识库</span>
        <span class="separator" v-if="resourceLabel">|</span>
        <span class="description" v-if="resourceLabel">知识库: {{ resourceLabel }}</span>
        <span class="separator" v-if="queryText">|</span>
        <span class="description">{{ queryText }}</span>
        <span class="separator" v-if="resultSummary">|</span>
        <span class="description" v-if="resultSummary">{{ resultSummary }}</span>
      </div>
    </template>
    <template v-if="result" #result>
      <div class="query-kb-result">
        <KbResultGroupedList v-if="result.chunks.length" :chunks="result.chunks" />

        <div v-if="hasGraphData" class="graph-result-card">
          <div class="graph-summary">
            图谱检索: 实体 {{ result.entities.length }} 个, 关系
            {{ result.relationships.length }} 条, 引用
            {{ result.references.length }} 条
          </div>

          <div v-if="result.entities.length > 0" class="graph-section">
            <div class="section-title">实体</div>
            <div class="entity-list">
              <div
                v-for="(entity, index) in result.entities"
                :key="`entity-${index}-${getEntityName(entity)}`"
                class="entity-item"
              >
                <div class="entity-header">
                  <span class="entity-name">{{ getEntityName(entity) }}</span>
                  <span class="entity-type">{{ getEntityType(entity) }}</span>
                </div>
                <div v-if="entity?.description" class="entity-description">
                  {{ getPreviewText(entity.description, 220) }}
                </div>
              </div>
            </div>
          </div>

          <div v-if="result.relationships.length > 0" class="graph-section">
            <div class="section-title">关系</div>
            <div class="relation-list">
              <div
                v-for="(relation, index) in result.relationships"
                :key="`relation-${index}`"
                class="relation-item"
              >
                <span class="relation-node">{{ relation?.src_id || '-' }}</span>
                <span class="relation-arrow">→</span>
                <span class="relation-node">{{ relation?.tgt_id || '-' }}</span>
                <span class="relation-keywords">{{ relation?.keywords || '关联' }}</span>
              </div>
            </div>
          </div>

          <div v-if="result.references.length > 0" class="graph-section">
            <div class="section-title">引用</div>
            <div class="reference-list">
              <a
                v-for="(reference, index) in result.references"
                :key="`reference-${index}`"
                class="reference-item"
                :href="getReferenceUrl(reference)"
                target="_blank"
                rel="noopener noreferrer"
              >
                {{ getReferenceLabel(reference, index) }}
              </a>
            </div>
          </div>
        </div>

        <div v-if="!result.chunks.length && !hasGraphData" class="no-results">
          未找到相关知识库内容
        </div>
      </div>
    </template>
  </BaseToolCall>
</template>

<script setup>
import { computed } from 'vue'
import BaseToolCall from '../BaseToolCall.vue'
import { getToolCallStatus, parseToolCallArgs } from '../toolRegistry'
import KbResultGroupedList from '@/modules/knowledge/ui/KbResultGroupedList.vue'
import { useKnowledgeBaseStore } from '@/modules/knowledge'
import { getToolCallResultContent, unwrapToolResultContent } from '@/modules/session/model/toolCallProjection'

const props = defineProps({
  toolCall: {
    type: Object,
    required: true
  }
})

const knowledgeBaseStore = useKnowledgeBaseStore()

const args = computed(() => parseToolCallArgs(props.toolCall))

const resourceLabel = computed(
  () => args.value.kb_name || knowledgeBaseStore.getKnowledgeBaseNameById(args.value.kb_id)
)
const queryText = computed(() => args.value.query_text || '')

// 历史工具可能返回数组、results 或 data.chunks。标题与正文共用同一次解包。
const result = computed(() => {
  const payload = unwrapToolResultContent(getToolCallResultContent(props.toolCall))
  const chunks = [payload, payload?.results, payload?.chunks, payload?.data?.chunks].find(Array.isArray)
  // 多段文本和残缺结果交给通用卡片，避免把错误提示当成检索命中。
  if (chunks?.some((chunk) => typeof chunk?.content !== 'string')) return null
  if (!chunks && ![payload?.entities, payload?.relationships, payload?.references].some(Array.isArray)) return null
  return {
    chunks: chunks ?? [],
    entities: Array.isArray(payload?.entities) ? payload.entities : [],
    relationships: Array.isArray(payload?.relationships) ? payload.relationships : [],
    references: Array.isArray(payload?.references) ? payload.references : []
  }
})

const hasGraphData = computed(() => {
  const { entities, relationships, references } = result.value
  return entities.length > 0 || relationships.length > 0 || references.length > 0
})

const resultSummary = computed(() => {
  if (!result.value || getToolCallStatus(props.toolCall) === 'error') return ''
  const chunkCount = result.value.chunks.length
  const entityCount = result.value.entities.length
  const relCount = result.value.relationships.length

  if (chunkCount > 0 && (entityCount > 0 || relCount > 0)) {
    return `${chunkCount} 条片段，${entityCount} 个实体`
  }
  if (chunkCount > 0) {
    return `${chunkCount} 个结果`
  }
  if (entityCount > 0 || relCount > 0) {
    return `${entityCount} 个实体，${relCount} 条关系`
  }
  if (props.toolCall.tool_call_result || props.toolCall.status === 'success') {
    return '未找到结果'
  }
  return ''
})

const getEntityName = (entity) => entity?.entity_name || entity?.name || '未命名实体'
const getEntityType = (entity) => entity?.entity_type || entity?.type || '未分类'

const getPreviewText = (text = '', maxLength = 100) => {
  const normalized = String(text)
  return normalized.length <= maxLength ? normalized : `${normalized.slice(0, maxLength)}...`
}

const getReferenceUrl = (reference) => reference?.file_path || reference?.url || '#'

const getReferenceLabel = (reference, index) => {
  const referenceId = reference?.reference_id || `#${index + 1}`
  const url = getReferenceUrl(reference)
  return `${referenceId}: ${url}`
}
</script>

<style scoped lang="less">
.query-kb-result {
  background: var(--gray-0);
  border-radius: 8px;
  padding: 4px;

  .graph-result-card {
    border: 1px solid var(--gray-150);
    border-radius: 8px;
    overflow: hidden;

    .graph-summary {
      padding: 6px 10px;
      background: var(--gray-25);
      font-size: 12px;
      color: var(--gray-700);
      border-bottom: 1px solid var(--gray-100);
    }

    .graph-section {
      padding: 6px 10px;
      border-bottom: 1px solid var(--gray-100);

      &:last-child {
        border-bottom: none;
      }

      .section-title {
        font-size: 12px;
        font-weight: 600;
        color: var(--gray-700);
        margin-bottom: 6px;
      }
    }

    .entity-list {
      display: flex;
      flex-direction: column;
      gap: 8px;

      .entity-item {
        border: 1px solid var(--gray-150);
        border-radius: 6px;
        padding: 6px 8px;

        .entity-header {
          display: flex;
          align-items: center;
          gap: 8px;
          margin-bottom: 6px;

          .entity-name {
            font-size: 13px;
            color: var(--gray-700);
            font-weight: 600;
          }

          .entity-type {
            font-size: 11px;
            color: var(--gray-600);
            background: var(--gray-25);
            border-radius: 4px;
            padding: 1px 6px;
          }
        }

        .entity-description {
          font-size: 12px;
          line-height: 1.5;
          color: var(--gray-700);
          white-space: pre-wrap;
        }
      }
    }

    .relation-list {
      display: flex;
      flex-direction: column;
      gap: 6px;

      .relation-item {
        display: flex;
        align-items: center;
        gap: 6px;
        font-size: 12px;
        color: var(--gray-700);

        .relation-node {
          background: var(--gray-25);
          border-radius: 4px;
          padding: 1px 6px;
        }

        .relation-arrow {
          color: var(--gray-500);
        }

        .relation-keywords {
          color: var(--gray-600);
          margin-left: auto;
          font-size: 11px;
        }
      }
    }

    .reference-list {
      display: flex;
      flex-direction: column;
      gap: 6px;

      .reference-item {
        font-size: 12px;
        color: var(--main-700);
        text-decoration: none;
        word-break: break-all;

        &:hover {
          text-decoration: underline;
        }
      }
    }
  }

  .no-results {
    border: 1px solid var(--gray-150);
    border-radius: 8px;
    padding: 8px 10px;
    font-size: 12px;
    color: var(--gray-600);
  }
}
</style>
