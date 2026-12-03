<template>
  <figure class="widget-chart" :aria-label="node.label">
    <figcaption v-if="!hideTitle" class="widget-chart-title">{{ node.label }}</figcaption>
    <template v-if="node.data.length">
      <div
        v-if="categorySeries && node.showLegend !== false"
        class="widget-chart-legend"
        aria-label="图例"
      >
        <button
          v-for="(name, index) in node.columns.slice(1)"
          :key="index"
          type="button"
          :aria-pressed="!hiddenSeries.includes(index)"
          :disabled="disabled"
          @click="toggleSeries(index)"
        >
          <span
            class="widget-chart-swatch"
            :style="{ background: colors[index % colors.length] }"
            aria-hidden="true"
          ></span
          >{{ name }}
        </button>
      </div>
      <p v-if="zeroWeights" class="widget-chart-empty" role="status">
        所有权重均为 0，可展开查看原始数据。
      </p>
      <div v-else :class="{ 'widget-parts': isParts, 'widget-pie': node.kind === 'pie' }">
        <div class="widget-plot">
          <div
            ref="canvas"
            class="widget-chart-canvas"
            :style="{ height: `${node.height || 240}px` }"
            role="img"
            :aria-label="`${node.label}，可展开查看数据`"
          ></div>
          <div
            v-if="node.kind === 'donut'"
            class="donut-total"
            :style="{ maxWidth: (node.height || 240) * 0.5 + 'px', '--digits': totalText.length }"
          >
            <strong>{{ totalText }}</strong
            ><small :title="node.columns[1] + '合计'">{{ node.columns[1] }}合计</small>
          </div>
        </div>
        <ul v-if="isParts" class="parts-legend" aria-label="图例">
          <li v-for="([name, value], i) in node.data" :key="i">
            <span
              class="widget-chart-swatch"
              :style="{ background: colors[i % colors.length] }"
            ></span>
            <span>{{ name }}</span
            ><strong>{{ total ? percent.format(value / total) : '—' }}</strong>
          </li>
        </ul>
      </div>
      <p
        v-if="categorySeries && hiddenSeries.length === node.columns.length - 1"
        class="widget-chart-empty"
        role="status"
      >
        已隐藏所有系列，点击图例恢复。
      </p>
      <details class="widget-chart-data">
        <summary>查看图表数据</summary>
        <WidgetDataView :node="table" />
      </details>
    </template>
    <p v-else class="widget-chart-empty" role="status">暂无图表数据</p>
  </figure>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import WidgetDataView from './WidgetDataView.vue'
import { categorySeriesKinds } from '@/shared/lib/widgetDataViews'
import { dataChartOption } from '@/shared/lib/widgetChartOptions'
import { init, registerMap, use } from 'echarts/core'
import {
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  RadarChart,
  HeatmapChart,
  BoxplotChart,
  FunnelChart,
  TreemapChart,
  SunburstChart,
  SankeyChart,
  CustomChart,
  CandlestickChart,
  ParallelChart
} from 'echarts/charts'
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  VisualMapComponent,
  GeoComponent,
  ParallelComponent
} from 'echarts/components'
import worldLand from '@/shared/assets/world-land.json'
import { SVGRenderer } from 'echarts/renderers'
import { useThemeStore } from '@/shared/model/theme'

use([
  BarChart,
  LineChart,
  PieChart,
  ScatterChart,
  RadarChart,
  HeatmapChart,
  BoxplotChart,
  FunnelChart,
  TreemapChart,
  SunburstChart,
  SankeyChart,
  CustomChart,
  CandlestickChart,
  ParallelChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  VisualMapComponent,
  GeoComponent,
  ParallelComponent,
  SVGRenderer
])
// Natural Earth 1:110m land（公共领域），离线底图仅绘制陆地轮廓。
registerMap('widget-world', worldLand)
const props = defineProps({
  node: { type: Object, required: true },
  disabled: Boolean,
  hideTitle: Boolean
})
const theme = useThemeStore()
const canvas = ref(null)
const colors = ref([])
const hiddenSeries = ref([])
let chart
const isParts = computed(() => ['pie', 'donut'].includes(props.node.kind))
const total = computed(() => props.node.data.reduce((sum, row) => sum + row[1], 0))
const formatted = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 15 })
const totalText = computed(() => formatted.format(total.value))
const zeroWeights = computed(
  () =>
    ['pie', 'donut', 'funnel', 'treemap', 'sunburst', 'sankey', 'bubble'].includes(
      props.node.kind
    ) && props.node.data.every((row) => row.at(-1) === 0)
)
const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })
const categorySeries = computed(() => categorySeriesKinds.includes(props.node.kind))
const table = computed(() => ({
  type: 'Table', label: props.node.label, columns: props.node.columns, data: props.node.data
}))

watch(
  canvas,
  (element, _, cleanup) => {
    if (!element) return
    const observer = new ResizeObserver(drawChart)
    observer.observe(element)
    drawChart()
    cleanup(() => {
      observer.disconnect()
      chart?.dispose()
      chart = undefined
    })
  },
  { flush: 'post' }
)
watch(
  () => props.node,
  () => {
    hiddenSeries.value = []
    drawChart()
  },
  { flush: 'post' }
)
watch(() => theme.isDark, drawChart, { flush: 'post' })

/** 只切换当前图表的查看状态，不发出业务动作。 */
function toggleSeries(key) {
  hiddenSeries.value = hiddenSeries.value.includes(key)
    ? hiddenSeries.value.filter((item) => item !== key)
    : [...hiddenSeries.value, key]
  drawChart()
}

/** 根据受限数据构建图表，主题与尺寸变化时更新同一实例。 */
function drawChart() {
  if (!canvas.value?.clientWidth) return
  const css = getComputedStyle(canvas.value)
  const color = (name) => css.getPropertyValue(name).trim()
  const ink = {
    text: color('--gray-900'),
    muted: color('--widget-muted'),
    surface: color('--widget-surface'),
    border: color('--widget-border'),
    accent: color('--main-700'),
    tint: color('--main-50')
  }
  colors.value = Array.from({ length: 10 }, (_, i) => color(`--chart-palette-${i + 1}`))
  chart ||= init(canvas.value, null, { renderer: 'svg' })
  chart.resize()
  const { tooltip, ...plot } = dataChartOption(props.node, ink, colors.value, hiddenSeries.value)
  chart.setOption(
    {
      animation: false,
      color: colors.value,
      textStyle: { color: ink.text, fontFamily: css.fontFamily },
      tooltip: {
        ...tooltip,
        trigger: categorySeries.value ? 'axis' : 'item',
        renderMode: 'richText',
        confine: true,
        backgroundColor: color('--widget-surface'),
        borderColor: color('--widget-border'),
        textStyle: { color: color('--gray-900') }
      },
      ...plot
    },
    true
  )
}
</script>

<style lang="less">
.yuxi-widget .widget-chart {
  margin: 0;
  width: 100%;
  min-width: 0;
  .widget-chart-title {
    margin-bottom: 8px;
    font-weight: 600;
  }
  .widget-chart-legend {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 16px;
    margin-bottom: 8px;
  }
  .widget-chart-legend button {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    border: 0;
    background: transparent;
    color: var(--widget-muted);
    font: inherit;
    font-size: 12px;
    padding: 4px 0;
    cursor: pointer;
  }
  .widget-chart-legend button[aria-pressed='false'] {
    opacity: 0.5;
    text-decoration: line-through;
  }
  .widget-chart-legend button:disabled {
    cursor: not-allowed;
  }
  .widget-chart-legend button:focus-visible {
    outline: 2px solid var(--main-700);
    outline-offset: 3px;
  }
  .widget-chart-swatch {
    width: 10px;
    height: 10px;
    border-radius: 3px;
    flex-shrink: 0;
  }
  .widget-chart-canvas {
    width: 100%;
    min-width: 0;
  }
  .widget-chart-empty {
    font-size: 13px;
    color: var(--widget-muted);
    margin: 8px 0;
  }
  .widget-chart-data {
    border-top: 1px solid var(--widget-border);
    margin-top: 12px;
    padding-top: 4px;
    font-size: 12px;
    color: var(--widget-muted);
  }
  .widget-chart-data summary {
    cursor: pointer;
    width: fit-content;
    padding: 5px 2px;
  }
  .widget-chart-data summary:hover {
    color: var(--gray-900);
  }
  .widget-chart-data summary:focus-visible {
    outline: 2px solid var(--main-700);
    outline-offset: 2px;
  }
  .widget-parts {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 24px;
    align-items: center;
    justify-content: center;
  }
  .widget-plot {
    position: relative;
    min-width: 0;
  }
  .widget-parts .widget-plot {
    flex: 1 1 210px;
    max-width: 340px;
  }
  .donut-total {
    position: absolute;
    inset: 0;
    margin: auto;
    width: 48%;
    container-type: inline-size;
    height: fit-content;
    text-align: center;
    pointer-events: none;
    line-height: 1.25;
  }
  .donut-total strong,
  .donut-total small {
    display: block;
  }
  .donut-total strong {
    font-size: clamp(9px, calc(150cqi / var(--digits)), 32px);
    letter-spacing: -0.025em;
    font-variant-numeric: tabular-nums;
  }
  .donut-total small {
    white-space: nowrap;
    text-overflow: ellipsis;
    overflow: hidden;
    margin-top: 3px;
    color: var(--widget-muted);
  }
  .parts-legend {
    flex: 1 1 170px;
    max-width: 240px;
    list-style: none;
    padding: 0;
    margin: 0;
  }
  .widget-pie {
    flex-direction: column;
  }
  .widget-pie .widget-plot {
    width: 100%;
    max-width: none;
    flex: none;
  }
  .widget-pie .parts-legend {
    display: flex;
    justify-content: center;
    flex-wrap: wrap;
    gap: 2px 16px;
    flex: none;
    max-width: 100%;
  }
  .widget-pie .parts-legend li {
    display: flex;
    flex-wrap: wrap;
  }
  .parts-legend .widget-chart-swatch {
    border-radius: 50%;
  }
  .parts-legend li {
    display: grid;
    grid-template-columns: 10px 1fr auto;
    align-items: center;
    gap: 8px;
    padding: 5px 0;
  }
  .parts-legend strong {
    font-variant-numeric: tabular-nums;
    font-weight: 600;
  }
}
</style>
