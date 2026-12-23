<template>
  <div ref="overlay" class="widget-pins">
    <span v-if="positions === null" class="pin-warning" role="status">标记过密，已隐藏标号</span>
    <svg v-else width="100%" height="100%" aria-hidden="true">
      <g v-for="({ x, y, cx, cy }, index) in positions" :key="index">
        <line :x1="x" :y1="y" :x2="cx" :y2="cy" />
        <circle :cx="x" :cy="y" r="3" />
        <circle :cx="cx" :cy="cy" :r="radius" />
        <text :x="cx" :y="cy" text-anchor="middle" dominant-baseline="central">
          {{ index + 1 }}
        </text>
      </g>
    </svg>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'

const props = defineProps({
  pins: { type: Array, required: true },
  ratio: { type: Number, required: true }
})
const overlay = ref(null)
const size = ref({ width: 0, height: 0 })
const radius = 12
let observer
onMounted(() => {
  observer = new ResizeObserver(([entry]) => {
    size.value = entry.contentRect
  })
  observer.observe(overlay.value)
})
onUnmounted(() => observer?.disconnect())

/** 图片完整居中显示。标号靠边时移入画面，连线仍指向百分比给出的原点。 */
const positions = computed(() => {
  const { width, height } = size.value
  if (!width || !height) return []
  const w = Math.min(width, height * props.ratio)
  const h = Math.min(height, width / props.ratio)
  const inset = radius + 3
  if (Math.min(w, h) < inset * 2) return null
  const left = (width - w) / 2
  const top = (height - h) / 2
  const points = []
  for (const pin of props.pins) {
    const x = left + (w * pin.x) / 100
    const y = top + (h * pin.y) / 100
    const cx = Math.max(left + inset, Math.min(left + w - inset, x))
    const cy = Math.max(top + inset, Math.min(top + h - inset, y))
    if (points.some((p) => Math.hypot(cx - p.cx, cy - p.cy) < radius * 2 + 2)) return null
    points.push({ x, y, cx, cy })
  }
  return points
})
</script>

<style lang="less">
.widget-pins {
  position: absolute;
  inset: 0;
  pointer-events: none;
  color: var(--gray-0);

  line,
  circle {
    stroke: currentColor;
    stroke-width: 2;
    fill: var(--widget-accent);
  }
  text {
    font-size: 13px;
    font-weight: 600;
    fill: currentColor;
    font-variant-numeric: tabular-nums;
  }
  .pin-warning {
    position: absolute;
    left: 50%;
    bottom: 6px;
    transform: translateX(-50%);
    width: max-content;
    max-width: 100%;
    padding: 3px 8px;
    border-radius: var(--radius-control);
    background: var(--gray-900);
    color: var(--gray-0);
    font-size: 12px;
  }
}
</style>
