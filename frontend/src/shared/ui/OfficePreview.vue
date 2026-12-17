<template>
  <div
    ref="hostRef"
    class="office-preview-host"
    @wheel.capture="zoomSpreadsheet"
    @pointerdown.capture="keepSlidesInPreview"
    @focusin.capture="keepSlidesInPreview"
  >
    <div v-if="failed" class="office-preview-status">
      <p class="office-preview-error" role="alert">
        <CircleAlert :size="18" aria-hidden="true" />
        <span>无法预览</span>
      </p>
      <a-button type="primary" @click="$emit('download')">下载原件</a-button>
    </div>
    <template v-else>
      <component
        :is="viewer.component"
        v-if="active && viewer"
        ref="viewerRef"
        class="office-preview-frame"
        :file="file"
        :options="viewerOptions"
        @load-start="reading = true"
        @load-complete="reading = false"
        @error="failed = true"
      />
      <div
        v-if="!active || !viewer || reading"
        class="office-preview-status office-preview-loading"
        role="status"
        aria-label="正在加载预览"
      >
        <LoaderCircle class="office-preview-spinner" :size="20" aria-hidden="true" />
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, onActivated, onDeactivated, ref, shallowRef, watch } from 'vue'
import { useResizeObserver } from '@vueuse/core'
import { CircleAlert, LoaderCircle } from '@lucide/vue'
import { useThemeStore } from '@/shared/model/theme'

const props = defineProps({
  file: { type: File, required: true }
})
defineEmits(['download'])

const themeStore = useThemeStore()
const hostRef = ref(null)
const viewerRef = ref(null)
const viewer = shallowRef(null)
const visible = ref(false)
const deactivated = ref(false)
const failed = ref(false)
const reading = ref(false)
const active = computed(() => visible.value && !deactivated.value)
const spreadsheet = computed(() => /\.xlsx?$/i.test(props.file.name))
const slides = computed(() => /\.pptx$/i.test(props.file.name))

// 表格会消费滚轮事件。组合键走预览器的缩放接口，普通滚轮仍交给表格。
function zoomSpreadsheet(event) {
  if (!spreadsheet.value || !viewerRef.value || reading.value || !event.deltaY) return
  if (!event.ctrlKey && !event.metaKey) return
  event.preventDefault()
  event.stopPropagation()
  if (event.deltaY < 0) viewerRef.value.zoomIn()
  else viewerRef.value.zoomOut()
}

// 放映器通过点击和聚焦激活全局快捷键。只读预览保留浏览器自己的 F5 行为。
function keepSlidesInPreview(event) {
  if (slides.value && event.target.closest?.('.pptx-viewer-shell')) event.stopPropagation()
}

const viewerOptions = computed(() => ({
  rendererMode: 'replace',
  renderers: viewer.value?.renderers,
  theme: themeStore.isDark ? 'dark' : 'light',
  locale: 'zh-CN',
  messages: { 'spreadsheet.state.rowsAndColumns': '共 {rows} 行，{cols} 列' },
  styleIsolation: spreadsheet.value || slides.value ? 'scoped' : 'shadow',
  toolbar: false
}))

// 隐藏面板和 KeepAlive 停用时卸载 FileViewer，由组件释放自己的 Worker 和渲染资源。
useResizeObserver(hostRef, ([entry]) => {
  visible.value = entry.contentRect.width > 0 && entry.contentRect.height > 0
})
onActivated(() => { deactivated.value = false })
onDeactivated(() => { deactivated.value = true })

watch([active, () => props.file], async ([isActive, file], [, previousFile]) => {
  if (file !== previousFile) {
    failed.value = false
    reading.value = false
  }
  if (!isActive || viewer.value || failed.value) return
  try {
    const [{ FileViewer }, , { configuredFileViewerRenderers }] = await Promise.all([
      import('@file-viewer/vue3'),
      import('@file-viewer/vue3/dist/file-viewer3.css'),
      import('virtual:file-viewer-renderers')
    ])
    viewer.value = { component: FileViewer, renderers: configuredFileViewerRenderers }
  } catch {
    if (props.file === file) failed.value = true
  }
})

</script>

<style scoped>
.office-preview-host {
  position: relative;
  isolation: isolate;
}

.office-preview-host,
.office-preview-frame {
  display: block;
  width: 100%;
  height: 100%;
  min-height: 0;
}

.office-preview-status {
  min-height: 260px;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 24px;
  text-align: center;
  color: var(--gray-500);
  font-size: 14px;
  line-height: 1.6;
}

/* FileViewer 的通用加载面板位于 Shadow DOM，沿用应用加载指示。 */
.office-preview-frame::part(loading-state) {
  display: none;
}

.office-preview-frame :deep(.pptx-slideshow-button),
.office-preview-frame :deep(.excel-wrapper .loading-brand),
.office-preview-frame :deep(.excel-wrapper .loading-kicker),
.office-preview-frame :deep(.excel-wrapper .loading-copy p) {
  display: none;
}

.office-preview-frame :deep(.excel-wrapper .loading-card),
.office-preview-frame :deep(.excel-wrapper .loading-copy) {
  display: contents;
}

.office-preview-frame :deep(.excel-wrapper .loading) {
  gap: 8px;
  background: var(--gray-0);
}

.office-preview-frame :deep(.excel-wrapper .loading-copy strong) {
  margin: 0;
  font-size: 14px;
  color: var(--color-text-secondary);
}

.office-preview-frame :deep(.excel-wrapper .loading-spinner) {
  width: 16px;
  height: 16px;
  border-width: 2px;
}

.office-preview-loading {
  position: absolute;
  inset: 0;
  z-index: 1;
  background: var(--gray-0);
}

.office-preview-spinner {
  animation: office-preview-spin 1s linear infinite;
  color: var(--color-primary-500);
}

.office-preview-error {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  color: var(--color-text-secondary);
}

@keyframes office-preview-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
