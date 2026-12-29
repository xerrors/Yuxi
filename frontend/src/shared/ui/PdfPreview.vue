<template>
  <div class="pdf-preview-container" ref="containerRef">
    <!-- 加载中状态 -->
    <div v-if="loading" class="pdf-status-view">
      <LoaderCircle class="pdf-spinner" :size="22" />
      <span class="pdf-status-text">正在加载 PDF 文档...</span>
    </div>

    <!-- 错误状态 -->
    <div v-else-if="error" class="pdf-status-view pdf-error-view">
      <CircleAlert :size="24" class="pdf-error-icon" />
      <span class="pdf-status-text">{{ error }}</span>
    </div>

    <!-- PDF 页面列表 -->
    <div v-else class="pdf-pages-scroll-wrapper">
      <div
        v-for="pageNum in totalPages"
        :key="pageNum"
        class="pdf-page-card"
        :data-page-number="pageNum"
      >
        <canvas :ref="(el) => setCanvasRef(el, pageNum)" class="pdf-canvas" />
        <div class="pdf-page-number-tag">{{ pageNum }} / {{ totalPages }}</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { CircleAlert, LoaderCircle } from '@lucide/vue'
import { resolvePdfLoadErrorMessage } from '@/shared/lib/pdfPreviewErrors'

const props = defineProps({
  url: {
    type: String,
    required: true
  }
})

const containerRef = ref(null)
const loading = ref(true)
const error = ref('')
const totalPages = ref(0)

const canvasMap = new Map()
let currentRenderTask = null
let pdfjsLibInstance = null
let currentPdfDoc = null
let currentLoadingTask = null
let resizeObserver = null
let resizeTimer = null
let lastRenderedWidth = 0
// 换文件和调整宽度都会使上一轮读取中的页面失效。
let revision = 0

const setCanvasRef = (el, pageNum) => {
  if (el) {
    canvasMap.set(pageNum, el)
  } else {
    canvasMap.delete(pageNum)
  }
}

const stopRendering = () => {
  revision += 1
  currentRenderTask?.cancel()
  currentRenderTask = null
}

const releasePdf = () => {
  clearTimeout(resizeTimer)
  stopRendering()
  currentPdfDoc = null
  currentLoadingTask?.destroy().catch(() => {
    // 旧文档的清理失败不影响新文档。
  })
  currentLoadingTask = null
}

const getPdfjs = async () => {
  if (pdfjsLibInstance) return pdfjsLibInstance

  const [pdfjs, workerUrlModule] = await Promise.all([
    import('pdfjs-dist'),
    import('pdfjs-dist/build/pdf.worker.min.mjs?url')
  ])

  pdfjs.GlobalWorkerOptions.workerSrc = workerUrlModule.default || workerUrlModule
  pdfjsLibInstance = pdfjs
  return pdfjs
}

// 获取容器可用的实际显示宽度
const getAvailableContainerWidth = () => {
  const container = containerRef.value
  if (!container) {
    return typeof window !== 'undefined' ? window.innerWidth : 800
  }

  // 优先取容器自身或其滚动父容器的实际 clientWidth
  const width =
    container.clientWidth ||
    container.parentElement?.clientWidth ||
    container.getBoundingClientRect().width ||
    800

  return width
}

const renderPage = (page, canvas, availableWidth) => {
  const scale = availableWidth / page.getViewport({ scale: 1 }).width
  const viewport = page.getViewport({ scale })
  const outputScale = window.devicePixelRatio || 1

  // 高分屏增大画布像素数，保留页面的显示尺寸。
  canvas.width = Math.floor(viewport.width * outputScale)
  canvas.height = Math.floor(viewport.height * outputScale)
  canvas.style.width = `${Math.floor(viewport.width)}px`
  canvas.style.height = `${Math.floor(viewport.height)}px`

  return page.render({
    canvasContext: canvas.getContext('2d'),
    transform: outputScale !== 1 ? [outputScale, 0, 0, outputScale, 0, 0] : null,
    viewport
  })
}

const renderAllPages = async (width = getAvailableContainerWidth()) => {
  const pdfDoc = currentPdfDoc
  if (!pdfDoc) return
  stopRendering()
  const seq = revision
  lastRenderedWidth = width
  const availableWidth = Math.max(width - 32, 120)

  for (let pageNum = 1; pageNum <= pdfDoc.numPages && seq === revision; pageNum++) {
    const canvas = canvasMap.get(pageNum)
    if (!canvas) continue
    try {
      const page = await pdfDoc.getPage(pageNum)
      if (seq !== revision) return
      currentRenderTask = renderPage(page, canvas, availableWidth)
      await currentRenderTask.promise
    } catch (err) {
      if (seq === revision && err?.name !== 'RenderingCancelledException') {
        console.error(`渲染 PDF 第 ${pageNum} 页失败:`, err)
      }
    } finally {
      if (seq === revision) currentRenderTask = null
    }
  }
}

const loadPdf = async () => {
  releasePdf()
  const seq = revision
  loading.value = true
  error.value = ''
  totalPages.value = 0

  if (!props.url) {
    loading.value = false
    error.value = '无效的 PDF 链接'
    return
  }

  try {
    const pdfjs = await getPdfjs()
    if (seq !== revision) return
    const loadingTask = pdfjs.getDocument({
      url: props.url,
      cMapUrl: '/assets/pdfjs-cmaps/',
      cMapPacked: true
    })
    currentLoadingTask = loadingTask

    const pdfDoc = await loadingTask.promise
    if (seq !== revision) return
    currentPdfDoc = pdfDoc
    totalPages.value = pdfDoc.numPages
    loading.value = false

    await nextTick()
    if (seq === revision) await renderAllPages()
  } catch (err) {
    if (seq !== revision) return
    if (err?.name !== 'RenderingCancelledException') {
      console.error('加载 PDF 失败:', err)
      error.value = resolvePdfLoadErrorMessage(err)
    }
    loading.value = false
  }
}

const handleResize = () => {
  if (!currentPdfDoc || loading.value || totalPages.value === 0) return

  clearTimeout(resizeTimer)
  resizeTimer = setTimeout(() => {
    const currentWidth = getAvailableContainerWidth()
    // 当容器宽度变化超过阈值时自适应重绘
    if (Math.abs(currentWidth - lastRenderedWidth) > 8) {
      renderAllPages(currentWidth)
    }
  }, 120)
}

watch(() => props.url, loadPdf)

onMounted(() => {
  loadPdf()

  if (typeof ResizeObserver !== 'undefined' && containerRef.value) {
    resizeObserver = new ResizeObserver(handleResize)
    // 监听父级或自身的变化
    const target = containerRef.value.parentElement || containerRef.value
    resizeObserver.observe(target)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  releasePdf()
  canvasMap.clear()
})
</script>

<style scoped>
.pdf-preview-container {
  display: flex;
  flex-direction: column;
  width: 100%;
  min-height: 100%;
  background: var(--gray-50);
  position: relative;
  user-select: text;
  box-sizing: border-box;
}

.pdf-status-view {
  flex: 1;
  min-height: 260px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 40px;
  color: var(--gray-600);
}

.pdf-spinner {
  animation: pdf-spin 1s linear infinite;
  color: var(--main-color);
}

.pdf-error-view {
  color: var(--color-error-700);
}

.pdf-error-icon {
  opacity: 0.85;
}

.pdf-status-text {
  font-size: 13px;
}

.pdf-pages-scroll-wrapper {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 24px;
  padding: 16px 12px 28px;
  width: 100%;
  box-sizing: border-box;
}

.pdf-page-card {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  max-width: 100%;
  box-shadow:
    0 4px 14px var(--shadow-2),
    0 1px 3px var(--shadow-0);
  /* 文档白纸使用不随明暗反转的白色，避免透明 PDF 背景透出深色界面。 */
  background: var(--color-text-inverse);
  border-radius: 4px;
  transition: box-shadow 0.2s ease;
}

.pdf-page-card:hover {
  box-shadow:
    0 6px 18px var(--shadow-3),
    0 2px 5px var(--shadow-1);
}

.pdf-canvas {
  display: block;
  max-width: 100%;
  height: auto;
  border-radius: 4px;
  background: var(--color-text-inverse);
}

.pdf-page-number-tag {
  position: absolute;
  bottom: -18px;
  right: 2px;
  font-size: 11px;
  color: var(--gray-600);
  user-select: none;
}

@keyframes pdf-spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
