<template>
  <div v-if="entries.length" class="tool-calls-container">
    <div v-if="shouldCollapseToolCalls" class="tool-calls-heading" :class="{ 'is-active': isActive }">
      <!-- 复用最新条目的原始 header；交互由同级展开按钮统一承接。 -->
      <div v-if="isActive" class="live-header" inert aria-hidden="true">
        <ReasoningBlockComponent
          v-if="latestEntry.type === 'reasoning'"
          :content="latestEntry.content"
          :is-active="false"
        />
        <ToolCallRenderer
          v-else
          :key="latestEntry.key"
          :tool-call="latestEntry.toolCall"
          :cooperation-view="cooperationView"
          appearance="timeline-preview"
        />
      </div>
      <button
        type="button"
        class="tool-calls-summary"
        :class="{ 'is-expanded': areToolCallsExpanded }"
        :aria-expanded="areToolCallsExpanded"
        :aria-label="isActive ? latestEntryLabel : undefined"
        @click="toggleToolCallsExpanded"
      >
        <span v-if="!isActive" class="summary-leading">
          <Atom size="15" aria-hidden="true" />
        </span>
        <span v-if="!isActive" class="summary-content">
          <span class="summary-title">{{ toolCallsSummaryTitle }}</span>
          <template v-if="toolCallsNamesMeta">
            <span class="summary-separator">·</span>
            <span class="summary-meta">{{ toolCallsNamesMeta }}</span>
          </template>
          <span class="summary-status-tag" v-if="statusSummary">{{ statusSummary }}</span>
        </span>
        <span class="summary-trailing">
          <ChevronDown
            :size="14"
            class="summary-chevron"
            :class="{ 'is-collapsed': !areToolCallsExpanded }"
            aria-hidden="true"
          />
        </span>
      </button>
    </div>

    <div
      class="tool-calls-collapse-panel"
      :class="{ 'is-expanded': !shouldCollapseToolCalls || areToolCallsExpanded }"
    >
      <div class="tool-calls-collapse-inner">
        <div class="tool-calls-panel" :class="{ 'is-grouped': shouldCollapseToolCalls }">
          <div v-for="entry in groupedEntries" :key="entry.key" class="tool-call-container">
            <ReasoningBlockComponent
              v-if="entry.type === 'reasoning'"
              :content="entry.content"
              :is-active="isActive && entry === latestEntry"
            />
            <CooperationTool
              v-else-if="entry.type === 'cooperation'"
              :tool-call="entry.toolCalls[0]"
              :tool-calls="entry.toolCalls"
              :cooperation-view="cooperationView"
            />
            <ToolCallRenderer
              v-else
              :tool-call="entry.toolCall"
              :cooperation-view="cooperationView"
              appearance="timeline"
              :default-expanded="false"
            />
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { ChevronDown, Atom } from '@lucide/vue'
import { useAgentStore } from '@/modules/agents'
import ReasoningBlockComponent from '@/modules/session/ui/ReasoningBlockComponent.vue'
import { groupCooperationEntries } from '@/modules/session/model/cooperationToolView'
import ToolCallRenderer from './tools/ToolCallRenderer.vue'
import { getToolCallId, getToolCallDisplayStatus, getToolName } from './tools/toolRegistry'
import { CooperationTool } from './tools/toolRenderers.js'

const agentStore = useAgentStore()
const props = defineProps({
  cooperationView: { type: Object, default: null },
  entries: { type: Array, required: true },
  isActive: Boolean
})

// 协作合并只影响展示。摘要和状态统计仍按原调用计数，推理不计入工具。
const groupedEntries = computed(() =>
  props.cooperationView ? groupCooperationEntries(props.entries) : props.entries
)
const toolCalls = computed(() =>
  props.entries.filter((entry) => entry.type === 'tool').map((entry) => entry.toolCall)
)
const hasReasoning = computed(() => props.entries.some((entry) => entry.type === 'reasoning'))
const shouldCollapseToolCalls = computed(() => props.entries.length > 1 || hasReasoning.value)
const areToolCallsExpanded = ref(false)

watch(() => props.isActive, () => {
  areToolCallsExpanded.value = false
})

// 分组摘要保留旧调用的专属标签，工具卡片使用通用工具名。
const getToolCallLabel = (call) =>
  String(call?.display_label || '').trim() || getToolName(getToolCallId(call), agentStore)

const latestEntry = computed(() => props.entries.at(-1))
const latestEntryLabel = computed(() =>
  latestEntry.value?.type === 'reasoning' ? '思考' : getToolCallLabel(latestEntry.value?.toolCall)
)

const toolCallsSummaryTitle = computed(() => {
  const count = toolCalls.value.length
  if (!count) return '推理过程'
  return hasReasoning.value ? `推理与工具调用 · ${count} 个工具` : `已调用 ${count} 个工具`
})

const toolCallsNamesMeta = computed(() => {
  if (toolCalls.value.length < 2) return ''
  const names = [...new Set(toolCalls.value.map(getToolCallLabel).filter(Boolean))]
  return names.slice(0, 3).join(' · ') + (names.length > 3 ? ` +${names.length - 3}` : '')
})

const statusSummary = computed(() => {
  const counts = {}
  for (const call of toolCalls.value) {
    const status = getToolCallDisplayStatus(call)
    counts[status] = (counts[status] || 0) + 1
  }
  const parts = []
  if (counts.error) parts.push(`${counts.error} 失败`)
  if (counts.incomplete) parts.push(`${counts.incomplete} 未完成`)
  if (counts.running) parts.push(`${counts.running} 进行中`)
  return parts.join(' · ')
})

const toggleToolCallsExpanded = () => {
  areToolCallsExpanded.value = !areToolCallsExpanded.value
}
</script>

<style lang="less" scoped>
.tool-calls-container {
  width: 100%;
  min-width: 0;
  max-width: 100%;
  margin-block: 8px;
  padding: 0;
  display: flex;
  flex-direction: column;

  .tool-calls-heading {
    position: relative;
    min-width: 0;

    &.is-active {
      width: fit-content;
      max-width: 100%;
      padding-right: 22px;

      .tool-calls-summary {
        position: absolute;
        inset: 0;
        justify-content: flex-end;
      }
    }
  }

  .live-header {
    min-width: 0;
    pointer-events: none;
    // 遮罩只改变明暗，保留专用 header 的继承色与文字布局。
    mask-image: linear-gradient(110deg, #000 35%, #0005 50%, #000 65%);
    mask-size: 250% 100%;
    animation: live-header-shimmer 2s linear infinite;

    :deep(.tool-expand-icon),
    :deep(.tool-content) {
      display: none;
    }
  }

  .tool-calls-summary {
    appearance: none;
    width: 100%;
    max-width: 100%;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    min-height: 28px;
    color: var(--gray-600);
    text-align: left;
    cursor: pointer;
    outline: none;
    border: none;
    padding: 0;
    transition: color 0.15s ease;
    user-select: none;
    background: transparent;

    &:focus-visible {
      outline: 2px solid var(--main-300);
      outline-offset: 2px;
    }

    &:hover,
    &.is-expanded {
      color: var(--gray-800);
    }

    &:is(:hover, :focus-visible, .is-expanded) .summary-trailing {
      opacity: 1;
    }

    .summary-leading {
      display: inline-flex;
      align-items: center;
      flex-shrink: 0;
    }

    .summary-content {
      min-width: 0;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      font-size: 13px;
    }

    .summary-title {
      font-weight: 400;
      white-space: nowrap;
    }

    .summary-separator {
      flex-shrink: 0;
    }

    .summary-meta {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .summary-status-tag {
      margin-left: 4px;
      font-size: 11px;
      padding: 0 4px;
      border-radius: 4px;
      white-space: nowrap;
      font-weight: normal;
    }

    .summary-trailing {
      display: inline-flex;
      align-items: center;
      flex-shrink: 0;
      opacity: 0;
    }

    .summary-chevron {
      flex-shrink: 0;
      transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1);

      &.is-collapsed {
        transform: rotate(-90deg);
      }
    }
  }

  .tool-calls-collapse-panel {
    display: grid;
    grid-template-rows: 0fr;
    transition:
      grid-template-rows 0.24s cubic-bezier(0.16, 1, 0.3, 1),
      visibility 0.24s ease;
    visibility: hidden;
    min-width: 0;

    &.is-expanded {
      grid-template-rows: 1fr;
      visibility: visible;
    }
  }

  .tool-calls-collapse-inner {
    min-width: 0;
    overflow: hidden;
    min-height: 0;
    opacity: 0;
    transform: translateY(-4px);
    transition:
      opacity 0.2s ease,
      transform 0.2s cubic-bezier(0.16, 1, 0.3, 1);
  }

  .tool-calls-collapse-panel.is-expanded .tool-calls-collapse-inner {
    opacity: 1;
    transform: translateY(0);
  }

  .tool-calls-panel {
    margin-top: 6px;
    margin-bottom: 8px;

    &.is-grouped {
      margin-left: 7px;
      padding-left: 16px;
      border-left: 1px solid var(--gray-150);
    }
  }

  .tool-call-container {
    min-width: 0;
    margin-bottom: 4px;
    &:last-child {
      margin-bottom: 0;
    }
  }
}

@keyframes live-header-shimmer {
  from { mask-position: 150% 0; }
  to { mask-position: -50% 0; }
}
</style>
