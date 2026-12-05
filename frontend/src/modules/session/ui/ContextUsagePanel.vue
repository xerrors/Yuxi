<template>
  <section class="state-section token-usage-section" aria-label="上下文使用情况">
    <button
      ref="usageCard"
      type="button"
      class="token-usage-context-card"
      :aria-expanded="expanded"
      :aria-controls="detailsId"
      @click="expanded = !expanded"
    >
      <span class="token-usage-card-main-row">
        <strong class="token-usage-card-percent">{{ tokenUsageHeaderPercentLabel }}</strong>
        <span class="token-usage-card-meta">
          <span class="token-usage-card-title">上下文占用</span>
          <span class="token-usage-card-summary">{{ tokenUsageStackHeadLabel }}</span>
          <ChevronDown
            :size="14"
            class="state-section-chevron"
            :class="{
              'is-collapsed': !expanded
            }"
          />
        </span>
      </span>

      <span class="token-usage-stack-track" role="img" aria-label="上下文占用与最近构成">
        <span class="token-usage-stack-fill" :style="{ width: `${tokenUsagePercent ?? 0}%` }">
          <span
            v-for="segment in tokenUsageBarSegments"
            :key="segment.key"
            class="token-usage-stack-segment"
            :class="segment.tone"
            :style="{ flexGrow: segment.value }"
            :title="`${segment.label}: ${segment.valueLabel}`"
          ></span>
        </span>
      </span>

      <span v-if="expanded && tokenUsageSegments.length" class="token-usage-composition-list">
        <span
          v-for="segment in tokenUsageSegments"
          :key="segment.key"
          class="token-usage-composition-item"
        >
          <span><i :class="segment.tone"></i>{{ segment.label }}</span>
          <strong>{{ segment.valueLabel }}</strong>
        </span>
      </span>

      <span v-if="hasTokenUsageMetrics" class="token-usage-stats token-usage-card-metrics">
        <span v-for="field in metricFields" :key="field.key" :class="field.className">
          <small :title="metricTitle(field.summaryTitle, sessionMetricLabels[field.samples])">{{ field.label }}</small>
          <strong>{{ sessionMetricLabels[field.key] ?? '--' }}</strong>
        </span>
      </span>
    </button>
    <p v-if="metricsError" class="token-usage-metrics-error" role="status">
      模型指标统计暂不可用
    </p>
    <p v-else-if="!modelMetrics" class="token-usage-metrics-error" role="status">
      正在读取模型指标…
    </p>
    <div class="state-collapse-panel" :class="{ 'is-expanded': expanded }" :inert="!expanded">
      <div class="state-collapse-inner">
        <div :id="detailsId" class="token-usage-details">
          <div v-if="tokenUsageModelItems.length" class="token-usage-model-list">
            <article
              v-for="model in tokenUsageModelItems"
              :key="model.key"
              class="token-usage-model-item"
              :title="model.detail"
            >
              <header class="token-usage-model-header">
                <div>
                  <strong :title="model.name">{{ model.name }}</strong>
                  <span v-if="model.responseModel">响应 {{ model.responseModel }}</span>
                </div>
                <span v-if="model.callCount !== null">{{ model.callCount }} 次调用</span>
              </header>
              <div class="token-usage-stats token-usage-model-stats">
                <span v-for="field in metricFields" :key="field.key" :class="field.className">
                  <small :title="metricTitle(field.title, model[field.samples])">{{ field.label }}</small>
                  <strong>{{ model[field.key] }}</strong>
                </span>
              </div>
            </article>
          </div>
          <p v-else-if="modelMetrics && !metricsError" class="token-usage-metrics-error">
            暂无模型用量样本
          </p>

          <div v-if="tokenUsageSupplementRows.length" class="token-usage-supplement">
            <div
              v-for="item in tokenUsageSupplementRows"
              :key="item.key"
              class="token-usage-supplement-row"
            >
              <span>{{ item.label }}</span>
              <strong>{{ item.value }}</strong>
            </div>
          </div>

          <p v-if="shouldSuggestContextCompression" class="context-compression-warning">
            当前上下文已达到压缩阈值的 {{ tokenUsageHeaderPercentLabel }}，建议先压缩再开始下一次运行。
          </p>
          <button
            v-if="usage"
            type="button"
            class="context-compression-btn"
            :aria-busy="compressing"
            :disabled="compressing || compressionDisabled"
            @click="emit('compress')"
          >
            <LoaderCircle v-if="compressing" :size="14" class="yuxi-rotate" aria-hidden="true" />
            <ListCollapse v-else :size="14" aria-hidden="true" />
            {{ compressing ? '正在压缩…' : '压缩上下文' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup>
import { computed, ref, useId } from 'vue'
import { ChevronDown, ListCollapse, LoaderCircle } from '@lucide/vue'
import {
  formatTokenCount,
  formatTokenRatio,
  toFiniteNumber,
  getContextUsageSegments,
  getModelTimingLabels,
  getModelUsageItems,
  resolveContextUsageSummary,
  shouldSuggestContextCompression as isContextCompressionSuggested
} from '../model/contextUsage'

const props = defineProps({
  usage: { type: Object, default: null },
  modelMetrics: { type: Object, default: null },
  metricsError: { type: Boolean, default: false },
  compressing: { type: Boolean, default: false },
  compressionDisabled: { type: Boolean, default: false }
})
const emit = defineEmits(['compress'])
const usageCard = ref(null)
const detailsId = useId()
defineExpose({ usageCard })
const metricFields = [
  {
    key: 'tokenLabel',
    className: 'is-tokens',
    label: 'Token',
    summaryTitle: '本会话累计模型 Token 用量'
  },
  {
    key: 'cacheHitLabel',
    className: 'is-cache-hit',
    label: '缓存命中率',
    summaryTitle: '本会话累计缓存命中率'
  },
  {
    key: 'ttftLabel',
    className: 'is-ttft',
    label: 'TTFT',
    samples: 'ttftSamples',
    title: 'Time to first token',
    summaryTitle: '本会话平均首 Token 延迟'
  },
  {
    key: 'tpsLabel',
    className: 'is-tps',
    label: 'TPS',
    samples: 'tpsSamples',
    title: 'Tokens per second',
    summaryTitle: '本会话每秒输出 Token 数'
  }
]
/** 指标样本数独立于模型总调用数。 */
function metricTitle(label, samples) {
  return samples == null ? label : `${label}（${samples} 次调用）`
}
const expanded = ref(false)
const currentTokenUsage = computed(() => props.usage)
const summary = computed(() => resolveContextUsageSummary(props.usage))
const tokenUsageSegments = computed(() => getContextUsageSegments(props.usage))
const tokenUsagePressureTotal = computed(() => summary.value.usedTokens)
const tokenUsageContextRatio = computed(() => summary.value.ratio)
const tokenUsagePercent = computed(() =>
  tokenUsageContextRatio.value === null ? null : tokenUsageContextRatio.value * 100
)
const shouldSuggestContextCompression = computed(() =>
  isContextCompressionSuggested(tokenUsageContextRatio.value)
)
const tokenUsageHeaderPercentLabel = computed(() => {
  const percent = tokenUsagePercent.value
  if (percent === null) return '--'
  if (percent > 0 && percent < 1) return '<1%'
  return `${Math.round(percent)}%`
})
const tokenUsageStackHeadLabel = computed(() => {
  const summaryTriggerTokens = toFiniteNumber(currentTokenUsage.value?.summary_trigger_tokens)
  if (summaryTriggerTokens && summaryTriggerTokens > 0) {
    return `${formatTokenCount(tokenUsagePressureTotal.value)} / ${formatTokenCount(summaryTriggerTokens)}`
  }
  return formatTokenCount(tokenUsagePressureTotal.value)
})
const tokenUsageThreadTotal = computed(() => {
  const total = toFiniteNumber(currentTokenUsage.value?.thread?.total?.total_tokens)
  return total === null ? null : Math.max(total, 0)
})
const tokenUsageThreadTotalLabel = computed(() => {
  if (!tokenUsageThreadTotal.value) return null
  return formatTokenCount(tokenUsageThreadTotal.value)
})
const tokenUsageCacheHitLabel = computed(() => {
  const models = currentTokenUsage.value?.thread?.models
  if (!models || typeof models !== 'object' || Object.keys(models).length === 0) return null
  let observedInputTokens = 0
  let cacheReadTokens = 0
  let observedCalls = 0
  Object.values(models).forEach((bucket) => {
    if (!bucket || typeof bucket !== 'object') return
    observedInputTokens += Math.max(toFiniteNumber(bucket.cache_observed_input_tokens) || 0, 0)
    cacheReadTokens += Math.max(toFiniteNumber(bucket.cache_read_input_tokens) || 0, 0)
    observedCalls += Math.max(toFiniteNumber(bucket.cache_observed_call_count) || 0, 0)
  })
  if (observedCalls <= 0 || observedInputTokens <= 0) return null
  return formatTokenRatio(cacheReadTokens / observedInputTokens)
})
const sessionMetricLabels = computed(() => ({
  tokenLabel: tokenUsageThreadTotalLabel.value,
  cacheHitLabel: tokenUsageCacheHitLabel.value,
  ...getModelTimingLabels(props.modelMetrics?.summary)
}))
const hasTokenUsageMetrics = computed(
  () => metricFields.some(({ key }) => {
    const label = sessionMetricLabels.value[key]
    return label !== null && label !== '--'
  })
)
const tokenUsageBarSegments = computed(() =>
  tokenUsageSegments.value.filter((segment) => segment.key !== 'cut')
)
const tokenUsageModelItems = computed(() =>
  getModelUsageItems(props.usage, props.modelMetrics?.models)
)
const tokenUsageSupplementRows = computed(() => {
  const usage = currentTokenUsage.value
  if (!usage) return []
  const rows = []
  const latest = usage.latest && typeof usage.latest === 'object' ? usage.latest : null

  if (latest?.usage && typeof latest.usage === 'object') {
    rows.push({
      key: 'latestUsage',
      label: '最近调用',
      value: `输入 ${formatTokenCount(latest.usage.input_tokens)} · 输出 ${formatTokenCount(latest.usage.output_tokens)}`
    })
  }
  return rows
})
</script>

<style scoped lang="less">
.state-section-chevron {
  flex-shrink: 0;
  color: var(--gray-400);
  transition:
    transform 0.22s cubic-bezier(0.16, 1, 0.3, 1),
    color 0.18s ease;

  &.is-collapsed {
    transform: rotate(-90deg);
  }
}

.state-collapse-panel {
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

.state-collapse-inner {
  overflow: hidden;
  min-height: 0;
  opacity: 0;
  transform: translateY(-4px);
  transition:
    opacity 0.2s ease,
    transform 0.2s cubic-bezier(0.16, 1, 0.3, 1);
}

.state-collapse-panel.is-expanded .state-collapse-inner {
  opacity: 1;
  transform: translateY(0);
}

.token-usage-section {
  display: flex;
  flex-direction: column;

  .state-collapse-panel.is-expanded {
    margin-top: 8px;
  }
}

.token-usage-context-card {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--gray-150);
  border-radius: 10px;
  background: var(--gray-0);
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    border-color 0.18s ease,
    background 0.18s ease;

  &:hover {
    border-color: var(--gray-200);
    background: var(--gray-10);

    .token-usage-card-title,
    .token-usage-card-summary,
    .state-section-chevron {
      color: var(--gray-800);
    }
  }

  &:focus-visible {
    outline: 2px solid var(--main-200);
    outline-offset: 2px;
  }
}

.token-usage-card-main-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}

.token-usage-card-percent {
  display: block;
  color: var(--gray-900);
  font-size: 18px;
  font-weight: 600;
  font-variant-numeric: proportional-nums;
  line-height: 1.1;
}

.token-usage-card-meta {
  min-width: 0;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.token-usage-card-title {
  font-size: 11px;
  font-weight: 500;
  color: var(--gray-500);
  white-space: nowrap;
}

.token-usage-card-summary {
  min-width: 0;
  overflow: hidden;
  color: var(--gray-500);
  font-size: 11px;
  font-variant-numeric: proportional-nums;
  text-align: right;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.token-usage-details {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 0 2px;
}

.token-usage-metrics-error {
  margin: 0;
  padding: 0 4px;
  color: var(--color-warning-700);
  font-size: 11px;
  line-height: 1.5;
}

.token-usage-model-list {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--gray-150);
  border-radius: 9px;
  overflow: hidden;
}

.token-usage-model-item {
  padding: 11px;
  background: var(--gray-0);
  border-bottom: 1px solid var(--gray-150);
  transition: background-color 0.18s ease;

  &:hover {
    background: var(--gray-10);
  }
}

.token-usage-model-item:last-child {
  border-bottom: 0;
}

.token-usage-model-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}

.token-usage-model-header > div {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.token-usage-model-header strong {
  overflow: hidden;
  color: var(--gray-900);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.token-usage-model-header span {
  font-size: 11px;
  color: var(--gray-500);
}

.token-usage-model-header > span {
  flex-shrink: 0;
  padding: 2px 6px;
  border-radius: 999px;
  background: var(--gray-50);
}

.token-usage-stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}

.token-usage-stats > span {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.token-usage-stats small {
  color: var(--gray-500);
  font-size: 10px;
}

.token-usage-stats strong {
  overflow-wrap: anywhere;
  color: var(--gray-900);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: proportional-nums;
}

.token-usage-stack-track {
  display: block;
  height: 10px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--gray-100);
}

.token-usage-stack-fill {
  display: flex;
  gap: min(1px, 5%);
  height: 100%;

  &:empty {
    background: var(--gray-400);
  }
}

.token-usage-stack-segment {
  flex-basis: 0;
}

.token-usage-composition-list {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 12px;
}

.token-usage-composition-item {
  min-width: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  color: var(--gray-500);
  font-size: 11px;
}

.token-usage-composition-item > span {
  min-width: 0;
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.token-usage-composition-item strong {
  color: var(--gray-800);
  font-weight: 600;
  font-variant-numeric: proportional-nums;
}

.token-usage-composition-item i {
  width: 7px;
  height: 7px;
  flex-shrink: 0;
  border-radius: 2px;
  background: var(--gray-300);
}

.token-usage-stack-segment,
.token-usage-composition-item i {
  &.is-cut {
    background-color: var(--main-500);
    background-image: repeating-linear-gradient(
      135deg,
      var(--main-30) 0,
      var(--main-30) 1px,
      transparent 1px,
      transparent 4px
    );
  }

  &.is-messages {
    background: var(--chart-palette-1);
  }

  &.is-tool-messages {
    background: var(--chart-palette-6);
  }

  &.is-summary {
    background: var(--chart-palette-5);
  }

  &.is-system {
    background: var(--chart-palette-2);
  }

  &.is-tools {
    background: var(--chart-palette-3);
  }

  &.is-overhead {
    background: var(--gray-300);
  }
}

.token-usage-supplement {
  display: flex;
  flex-direction: column;
  padding: 0 4px;
}

.token-usage-supplement-row {
  min-width: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 5px 0;
  border-bottom: 1px solid var(--gray-100);
  font-size: 11px;
  color: var(--gray-500);
}

.token-usage-supplement-row:last-child {
  border-bottom: 0;
}

.token-usage-supplement-row span,
.token-usage-supplement-row strong {
  min-width: 0;
}

.token-usage-supplement-row strong {
  color: var(--gray-800);
  font-weight: 600;
  font-variant-numeric: proportional-nums;
  text-align: right;
}

.context-compression-warning {
  margin: 0;
  color: var(--color-warning-700);
  font-size: 11px;
  line-height: 1.55;
}

.context-compression-btn {
  display: inline-flex;
  align-items: center;
  justify-self: start;
  gap: 6px;
  min-height: 28px;
  padding: 2px 8px;
  border: 1px solid var(--border-surface);
  border-radius: 6px;
  background: var(--gray-0);
  color: var(--color-text-secondary);
  font-size: 12px;
  cursor: pointer;

  &:hover:not(:disabled) {
    background: var(--gray-100);
  }

  &:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
}

@media (prefers-reduced-motion: reduce) {
  .state-section-chevron,
  .state-collapse-panel,
  .state-collapse-inner {
    transition: none;
  }
}
</style>
