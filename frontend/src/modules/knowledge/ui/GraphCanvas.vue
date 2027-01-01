<template>
  <div class="graph-canvas-container" ref="rootEl">
    <div v-show="graphData.nodes.length > 0" class="graph-canvas" ref="container"></div>
    <div class="slots">
      <div v-if="$slots.top" class="overlay">
        <slot name="top" />
      </div>
      <div class="graph-stats-wrapper" v-if="graphData.nodes.length > 0">
        <transition name="stats-panel">
          <div v-if="activeStatsPanel" class="floating-panel type-stats-card">
            <div class="panel-header">
              <span class="panel-title">
                {{ activeStatsPanel === 'node' ? '实体类型' : '关系类型' }}
              </span>
            </div>
            <div class="panel-body">
              <div class="type-stats-list">
                <div
                  v-for="item in activeTypeStats"
                  :key="item.name"
                  class="type-stats-row"
                  :title="`${item.name}: ${item.count}`"
                >
                  <span class="type-color" :style="{ backgroundColor: item.color }"></span>
                  <span class="type-name">{{ item.name }}</span>
                  <span class="type-count">{{ item.count }}</span>
                </div>
              </div>
            </div>
          </div>
        </transition>
        <div class="floating-panel graph-stats-panel">
          <button
            class="stat-item"
            :class="{ active: activeStatsPanel === 'node' }"
            type="button"
            @click="toggleStatsPanel('node')"
          >
            <span class="stat-label">实体</span>
            <span class="stat-value">{{ visibleEntityNodes.length }}</span>
          </button>
          <button
            class="stat-item"
            :class="{ active: activeStatsPanel === 'edge' }"
            type="button"
            @click="toggleStatsPanel('edge')"
          >
            <span class="stat-label">关系</span>
            <span class="stat-value">{{ visibleRelationshipEdges.length }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { Graph } from '@antv/g6'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useThemeStore } from '@/shared/model/theme'

const props = defineProps({
  graphData: { type: Object, required: true }
})

const emit = defineEmits(['node-click', 'edge-click', 'canvas-click'])

const container = ref(null)
const rootEl = ref(null)
const themeStore = useThemeStore()
const activeStatsPanel = ref('')
const fitOptions = { when: 'overflow' }
let graphInstance = null
let resizeObserver = null
let resizeTimer = null

const defaultLayout = {
  type: 'd3-force',
  preventOverlap: true,
  alphaDecay: 0.1,
  alphaMin: 0.01,
  velocityDecay: 0.6,
  iterations: 150,
  force: {
    center: { x: 0.5, y: 0.5, strength: 0.1 },
    charge: { strength: -400, distanceMax: 600 },
    link: { distance: 100, strength: 0.8 }
  },
  collide: { radius: 40, strength: 0.8, iterations: 3 }
}

const CHUNK_NODE_LABEL = 'Chunk'
const CHUNK_NODE_COLOR = '#8c8c8c'
const CHUNK_MENTION_EDGE_LABEL = 'MENTIONS'
const NODE_LABEL_COLORS = [
  '#3996ae',
  '#5ad8a6',
  '#f6bd16',
  '#f27c7c',
  '#9581cc',
  '#6dc8ec',
  '#ff9d4d',
  '#92d050',
  '#e885ba'
]
const EDGE_LABEL_COLORS = [
  '#99add1',
  '#3996ae',
  '#13c2c2',
  '#faad14',
  '#f27c7c',
  '#9581cc',
  '#52c41a',
  '#ff9d4d'
]

function hashString(value) {
  let hash = 0
  for (let i = 0; i < value.length; i++) {
    hash = (hash << 5) - hash + value.charCodeAt(i)
    hash |= 0
  }
  return Math.abs(hash)
}

function getPaletteColor(label, colors) {
  return colors[hashString(label) % colors.length]
}

function getNodeVisualLabel(node) {
  return node?.type || node?.normalized?.type || node?.properties?.label || 'Entity'
}

function getNodeColor(node) {
  const label = getNodeVisualLabel(node)
  if (label === CHUNK_NODE_LABEL) return CHUNK_NODE_COLOR
  return getPaletteColor(label, NODE_LABEL_COLORS)
}

function getEdgeVisualLabel(edge) {
  return edge?.type || edge?.normalized?.type || 'RELATED_TO'
}

function getEdgeColor(edge) {
  return getPaletteColor(getEdgeVisualLabel(edge), EDGE_LABEL_COLORS)
}

function isEntityNode(node) {
  return getNodeVisualLabel(node) !== CHUNK_NODE_LABEL
}

function isEntityRelationEdge(edge) {
  return getEdgeVisualLabel(edge) !== CHUNK_MENTION_EDGE_LABEL
}

function buildTypeStats(items, getName, getColor) {
  const counts = new Map()
  for (const item of items || []) {
    const name = getName(item)
    counts.set(name, (counts.get(name) || 0) + 1)
  }
  return Array.from(counts, ([name, count]) => ({
    name,
    count,
    color: getColor({ type: name, normalized: { type: name } })
  })).sort((a, b) => b.count - a.count || a.name.localeCompare(b.name))
}

const visibleEntityNodes = computed(() => props.graphData.nodes.filter(isEntityNode))

const visibleRelationshipEdges = computed(() =>
  props.graphData.edges.filter(isEntityRelationEdge)
)

const nodeTypeStats = computed(() =>
  buildTypeStats(visibleEntityNodes.value, getNodeVisualLabel, getNodeColor)
)

const edgeTypeStats = computed(() =>
  buildTypeStats(visibleRelationshipEdges.value, getEdgeVisualLabel, getEdgeColor)
)

const activeTypeStats = computed(() =>
  activeStatsPanel.value === 'node' ? nodeTypeStats.value : edgeTypeStats.value
)

function toggleStatsPanel(type) {
  activeStatsPanel.value = activeStatsPanel.value === type ? '' : type
}

function handleStatsOutsideClick(event) {
  if (!activeStatsPanel.value || !rootEl.value) return
  const statsWrapper = rootEl.value.querySelector('.graph-stats-wrapper')
  if (!statsWrapper?.contains(event.target)) activeStatsPanel.value = ''
}

function formatData() {
  const data = props.graphData
  const degrees = new Map()

  for (const e of data.edges) {
    const s = String(e.source_id)
    const t = String(e.target_id)
    degrees.set(s, (degrees.get(s) || 0) + 1)
    degrees.set(t, (degrees.get(t) || 0) + 1)
  }

  const nodes = data.nodes.map((n) => ({
    id: String(n.id),
    data: {
      label: n.name ?? String(n.id),
      color: getNodeColor(n),
      degree: degrees.get(String(n.id)) || 0,
      original: n // 保存原始数据
    }
  }))

  const edges = data.edges.map((e, idx) => ({
    id: e.id ? String(e.id) : `edge-${idx}`,
    source: String(e.source_id),
    target: String(e.target_id),
    data: {
      label: e.type ?? '',
      color: getEdgeColor(e),
      original: e // 保存原始数据
    }
  }))

  return { nodes, edges }
}

function createGraph(width, height) {
  const styles = getComputedStyle(document.documentElement)
  const css = (name) => styles.getPropertyValue(name).trim()
  const graph = new Graph({
    container: container.value,
    width,
    height,
    autoFit: { type: 'view', options: fitOptions },
    layout: defaultLayout,
    data: formatData(),
    node: {
      type: 'circle',
      style: {
        labelText: (d) => d.data.label,
        labelFill: css('--gray-700'),
        labelWordWrap: true,
        labelMaxWidth: '300%',
        size: (d) => Math.min(15 + d.data.degree * 5, 50),
        fill: (d) => d.data.color,
        opacity: 0.9,
        stroke: css('--color-bg-container'),
        lineWidth: 1.5,
        shadowColor: css('--gray-400'),
        shadowBlur: 4
      }
    },
    edge: {
      type: 'quadratic',
      style: {
        labelText: (d) => d.data.label,
        labelFill: css('--gray-800'),
        labelBackground: true,
        labelBackgroundFill: css('--gray-100'),
        stroke: (d) => d.data.color,
        opacity: 0.8,
        lineWidth: 1.2,
        endArrow: true
      }
    },
    behaviors: [
      'drag-element',
      'zoom-canvas',
      'drag-canvas',
      'hover-activate',
      {
        type: 'click-select',
        degree: 1,
        state: 'selected', // 选中的状态
        neighborState: 'active', // 相邻节点附着状态
        unselectedState: 'inactive', // 未选中节点状态
        multiple: true,
        trigger: ['shift']
      }
    ]
  })

  graph.on('node:click', ({ target }) => {
    activeStatsPanel.value = ''
    emit('node-click', graph.getNodeData(target.id))
  })
  graph.on('edge:click', ({ target }) => {
    activeStatsPanel.value = ''
    emit('edge-click', graph.getEdgeData(target.id))
  })
  graph.on('canvas:click', () => {
    activeStatsPanel.value = ''
    emit('canvas-click')
  })
  return graph
}

function destroyGraph() {
  clearTimeout(resizeTimer)
  graphInstance?.destroy()
  graphInstance = null
}

/** 数据可能先于标签页显示。容器有尺寸后再绘制，缩放不重建力导向布局。 */
function syncCanvas() {
  if (!container.value || !props.graphData.nodes.length) return
  const { offsetWidth: width, offsetHeight: height } = container.value
  if (!width || !height) return

  if (!graphInstance) {
    const graph = createGraph(width, height)
    graphInstance = graph
    // G6 的 render 已执行布局和视口适配。
    graph.render().catch((error) => {
      if (graph === graphInstance) console.warn('图谱绘制失败:', error)
    })
    return
  }

  const [previousWidth, previousHeight] = graphInstance.getSize()
  if (width === previousWidth && height === previousHeight) return
  graphInstance.setSize(width, height)
  clearTimeout(resizeTimer)
  resizeTimer = setTimeout(() => graphInstance?.fitView(fitOptions), 150)
}

function clearFocus() {
  if (!graphInstance) return
  const { nodes, edges } = graphInstance.getData()
  const updates = Object.fromEntries([...nodes, ...edges].map(({ id }) => [id, []]))
  return graphInstance.setElementState(updates)
}

watch(
  [() => props.graphData, () => themeStore.isDark],
  () => {
    destroyGraph()
    syncCanvas()
  },
  { flush: 'post' }
)

onMounted(() => {
  document.addEventListener('click', handleStatsOutsideClick)
  if (window.ResizeObserver) {
    resizeObserver = new ResizeObserver(syncCanvas)
    resizeObserver.observe(container.value)
  } else {
    window.addEventListener('resize', syncCanvas)
  }
  syncCanvas()
})

onBeforeUnmount(() => {
  document.removeEventListener('click', handleStatsOutsideClick)
  resizeObserver?.disconnect()
  window.removeEventListener('resize', syncCanvas)
  destroyGraph()
})

defineExpose({ clearFocus })
</script>

<style lang="less">
.graph-canvas-container {
  position: relative;
  width: 100%;
  height: 100%;

  .graph-canvas {
    width: 100%;
    height: 100%;
  }

  .graph-stats-wrapper {
    position: absolute;
    bottom: 10px;
    right: 10px;
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 8px;
    pointer-events: auto;
    z-index: 10;
  }

  .floating-panel {
    background: var(--color-trans-light);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    border: 1px solid var(--gray-100);
    border-radius: 8px;
    box-shadow: 0 0 4px 0px var(--shadow-2);
    font-size: 13px;
    user-select: auto;

    .panel-header {
      display: flex;
      align-items: center;
      padding: 10px 14px;
      border-bottom: 1px solid var(--gray-200);
    }

    .panel-title {
      color: var(--gray-1000);
      font-size: 13px;
      font-weight: 600;
      line-height: 1.2;
    }

    .panel-body {
      padding: 10px 14px;
    }
  }

  .graph-stats-panel {
    display: flex;
    align-items: center;
    gap: 16px;
    padding: 6px 12px;

    .stat-item {
      display: flex;
      align-items: center;
      gap: 4px;
      padding: 2px 0;
      border: 0;
      background: transparent;
      cursor: pointer;
      font: inherit;
      line-height: 1.4;

      &:hover,
      &.active {
        .stat-label,
        .stat-value {
          color: var(--main-color);
        }
      }

      .stat-label {
        color: var(--color-text-secondary);
        font-weight: 500;
      }

      .stat-value {
        color: var(--color-text);
        font-weight: 600;
      }

      .stat-total {
        color: var(--gray-400);
        font-size: 11px;
      }
    }
  }

  .type-stats-card {
    width: 220px;
    max-width: calc(100vw - 40px);
    overflow: hidden;
    transform-origin: bottom right;
  }

  .type-stats-list {
    display: flex;
    flex-direction: column;
    gap: 2px;
    max-height: 220px;
    overflow-y: auto;
    padding-right: 2px;
  }

  .type-stats-row {
    display: grid;
    grid-template-columns: 12px minmax(0, 1fr) auto;
    align-items: center;
    gap: 8px;
    min-height: 28px;
    padding: 4px 6px;
    border-radius: 6px;

    &:hover {
      background: var(--gray-50);
    }
  }

  .type-color {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    box-shadow:
      0 0 0 1px var(--color-bg-container),
      0 0 0 2px var(--gray-200);
  }

  .type-name {
    min-width: 0;
    overflow: hidden;
    color: var(--gray-800);
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .type-count {
    color: var(--gray-1000);
    font-size: 12px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }

  .slots {
    // 让整层覆盖容器默认不接收指针事件（便于穿透到底下画布）
    pointer-events: none;
    position: absolute;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    z-index: 999;

    .overlay {
      width: 100%;
      flex-shrink: 0;
      flex-grow: 0;
      pointer-events: auto;
    }
  }
}

.stats-panel-enter-active,
.stats-panel-leave-active {
  transform-origin: bottom right;
  transition: transform 0.2s ease, opacity 0.2s ease;
}

.stats-panel-enter-from,
.stats-panel-leave-to {
  transform: translateY(8px) scaleY(0.96);
  opacity: 0;
}
</style>
