<template>
  <div v-if="node.type === 'Metric'" class="widget-metric">
    <div>
      <div class="data-label">{{ node.label }}</div>
      <strong class="metric-value">
        {{ node.value }}<small v-if="node.unit">{{ node.unit }}</small>
      </strong>
      <div
        v-if="node.change"
        class="metric-change"
        :class="`widget-color-${node.color || 'secondary'}`"
      >
        {{ node.change }}
      </div>
    </div>
    <svg
      v-if="node.trend"
      viewBox="0 0 100 42"
      class="metric-trend"
      role="img"
      :aria-label="`${node.label}趋势：${node.trend.join('，')}`"
    >
      <title>{{ node.trend.join(' → ') }}</title>
      <polygon :points="`1,41 ${points} 99,41`" fill="currentColor" opacity=".12" />
      <polyline :points="points" fill="none" stroke="currentColor" stroke-width="2" />
    </svg>
  </div>
  <div v-else-if="node.type === 'Progress'" class="widget-progress" :class="{ ranked: node.rank }">
    <span v-if="node.rank" class="data-label">{{ node.rank }}</span>
    <span class="meter-label">{{ node.label }}</span>
    <span class="meter-value">
      {{ node.value }}<template v-if="node.max !== undefined"> / {{ node.max }}</template>
      <span v-if="node.unit">{{ node.unit }}</span>
    </span>
    <progress
      :aria-label="node.label"
      :value="node.value"
      :max="node.max ?? 100"
      :class="`widget-color-${node.color || 'primary'}`"
    />
  </div>
  <div v-else-if="node.type === 'Table' || node.type === 'Chart'" class="widget-data-scroll">
    <p v-if="node.type === 'Chart'" class="data-label" role="status">
      图表绘制失败，请查看原始数据。
    </p>
    <table class="widget-data-table">
      <caption>{{ node.label }}</caption>
      <thead>
        <tr>
          <th v-for="(column, i) in node.columns" :key="i" scope="col">{{ column }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, i) in node.data" :key="i">
          <th scope="row">{{ row[0] }}</th>
          <td v-for="(value, j) in row.slice(1)" :key="j">{{ value }}</td>
        </tr>
      </tbody>
    </table>
    <p v-if="!node.data.length" class="data-label">暂无数据</p>
  </div>
  <ol v-else class="widget-timeline">
    <li v-for="(item, i) in node.items" :key="i">
      <span class="event-index" aria-hidden="true">{{ i + 1 }}</span>
      <div>
        <strong>{{ item.label }}</strong
        ><small v-if="item.time">{{ item.time }}</small>
      </div>
      <p v-if="item.detail">{{ item.detail }}</p>
    </li>
    <li v-if="!node.items.length" class="data-label">暂无事件</li>
  </ol>
</template>

<script setup>
import { computed } from 'vue'
const props = defineProps({ node: { type: Object, required: true } })
const points = computed(() => {
  const values = props.node.trend
  const low = Math.min(...values)
  const range = Math.max(...values) - low
  return values
    .map(
      (v, i) =>
        `${1 + (98 * i) / (values.length - 1)},${range ? 39 - (36 * (v - low)) / range : 21}`
    )
    .join(' ')
})
</script>

<style lang="less">
.yuxi-widget {
  .widget-color-primary,
  .widget-color-info { color: var(--widget-accent); }
  .widget-color-secondary { color: var(--widget-muted); }
  .widget-color-tertiary { color: var(--gray-500); }
  .widget-color-success { color: var(--color-success-700); }
  .widget-color-warning { color: var(--widget-contrast); }
  .widget-color-danger { color: var(--color-error-700); }
  .metric-value small {
    margin-left: 4px;
    font-size: 14px;
    font-weight: 500;
    letter-spacing: 0;
  }
  .widget-metric > div {
    min-width: 0;
  }
  .metric-change {
    font-size: 13px;
    line-height: 1.45;
  }
  .data-label,
  .widget-timeline small,
  .widget-timeline p {
    color: var(--widget-muted);
    font-size: 13px;
  }
  .widget-metric {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    min-width: 0;
    font-variant-numeric: tabular-nums;
  }
  .metric-value {
    display: block;
    font-size: 28px;
    letter-spacing: -0.025em;
    line-height: 1.25;
    margin: 4px 0;
    font-weight: 600;
  }
  .metric-trend {
    width: min(30%, 124px);
    flex: none;
    color: var(--widget-accent);
  }
  .widget-progress {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 6px 10px;
    align-items: center;
  }
  .meter-value {
    min-width: 0;
    text-align: end;
    font-variant-numeric: tabular-nums;
  }
  .meter-value span {
    margin-inline-start: 3px;
  }
  .widget-progress progress {
    grid-column: 1/-1;
    width: 100%;
    height: 8px;
    appearance: none;
    border: 0;
    border-radius: 5px;
    overflow: hidden;
    background: var(--widget-border);
  }
  .widget-progress progress::-webkit-progress-bar {
    background: var(--widget-border);
  }
  .widget-progress progress::-webkit-progress-value {
    background: currentColor;
    border-radius: 5px;
  }
  .widget-progress progress::-moz-progress-bar {
    background: currentColor;
  }
  .ranked {
    grid-template-columns: minmax(2ch, auto) minmax(0, 1fr) minmax(32px, 2fr) minmax(0, auto);
  }
  .ranked progress {
    grid-column: 3;
    grid-row: 1;
    height: 14px;
  }
  .ranked .meter-value {
    grid-column: 4;
  }
  .widget-data-scroll {
    min-width: 0;
    max-width: 100%;
    max-height: 360px;
    overflow: auto;
  }
  .widget-data-scroll .widget-data-table {
    width: 100%;
    margin: 0;
    border-collapse: collapse;
    font-variant-numeric: tabular-nums;
  }
  .widget-data-table caption {
    caption-side: top;
    text-align: start;
    color: var(--widget-muted);
    font-size: 13px;
    font-weight: 500;
    padding: 0 0 8px;
  }
  .widget-data-scroll .widget-data-table thead th {
    background: var(--widget-subtle);
    color: var(--widget-muted);
    font-size: 12px;
  }
  .widget-data-scroll .widget-data-table td,
  .widget-data-scroll .widget-data-table th {
    text-align: start;
    max-width: 28em;
    min-width: 4em;
    word-break: normal;
    overflow-wrap: break-word;
    padding: 9px 12px;
    border: 0;
    border-bottom: 1px solid var(--widget-border);
  }
  .widget-data-scroll .widget-data-table tbody tr:last-child > * {
    border-bottom: 0;
  }
  ol.widget-timeline {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .widget-timeline li {
    position: relative;
    padding: 0 0 16px 32px;
  }
  .widget-timeline li:last-child {
    padding-bottom: 0;
  }
  .widget-timeline li:not(:last-child)::after {
    content: '';
    position: absolute;
    left: 10px;
    top: 26px;
    bottom: 3px;
    border-left: 2px solid var(--widget-border);
  }
  .event-index {
    position: absolute;
    left: 0;
    top: 0;
    width: 22px;
    height: 22px;
    display: grid;
    place-items: center;
    border-radius: 50%;
    background: var(--gray-100);
    color: var(--gray-700);
    font-size: 13px;
    font-weight: 500;
  }
  .widget-timeline li > div {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    flex-wrap: wrap;
  }
  .widget-timeline p {
    margin: 4px 0 0;
  }
}
</style>
