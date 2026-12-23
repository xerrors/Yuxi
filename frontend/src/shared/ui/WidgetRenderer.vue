<template>
  <div class="yuxi-widget">
    <div v-if="parsed.error" class="widget-error" role="alert">
      <p>无法展示组件：{{ parsed.error }}</p>
      <details>
        <summary>查看原始内容</summary>
        <pre>{{ source }}</pre>
      </details>
    </div>
    <template v-else>
      <WidgetNode
        :node="parsed.node"
        :disabled="disabled || submitting || submitted"
        @action="handleAction"
        @preview="openPreview"
      />
      <p
        v-if="feedback"
        :class="['widget-notice', { 'widget-submit-error': failed }]"
        :role="failed ? 'alert' : 'status'"
      >
        {{ feedback }}
      </p>
    </template>
    <Modal
      :open="Boolean(preview)"
      :footer="null"
      :closable="false"
      :mask-closable="false"
      width="100%"
      wrap-class-name="widget-image-viewer"
      :wrap-props="{ 'aria-label': '图片预览', 'aria-modal': true }"
      destroy-on-close
      @cancel="preview = null"
    >
      <div v-if="preview" class="widget-viewer-layout">
        <div class="widget-viewer-toolbar">
          <button
            type="button"
            class="widget-viewer-button"
            aria-label="关闭图片预览"
            @click="preview = null"
          >
            <X :size="22" aria-hidden="true" />
          </button>
        </div>
        <div class="widget-viewer-stage">
          <div class="yuxi-widget widget-image-preview">
            <WidgetImage
              :key="preview.index"
              :node="previewNode"
              :pins="currentImage.pins"
              :previewable="false"
            />
          </div>
          <button
            v-if="preview.images.length > 1"
            type="button"
            class="widget-viewer-button widget-viewer-previous"
            aria-label="上一张"
            :disabled="preview.index === 0"
            @click="preview.index--"
          >
            <ChevronLeft :size="24" aria-hidden="true" />
          </button>
          <button
            v-if="preview.images.length > 1"
            type="button"
            class="widget-viewer-button widget-viewer-next"
            aria-label="下一张"
            :disabled="preview.index === preview.images.length - 1"
            @click="preview.index++"
          >
            <ChevronRight :size="24" aria-hidden="true" />
          </button>
        </div>
        <p class="widget-viewer-caption">
          {{ currentImage.caption || previewNode.alt }}
        </p>
      </div>
    </Modal>
  </div>
</template>

<script setup>
import { computed, provide, ref, watch } from 'vue'
import WidgetNode from '@/shared/ui/WidgetNode.vue'
import WidgetImage from '@/shared/ui/WidgetImage.vue'
import { Modal } from 'ant-design-vue'
import { X, ChevronLeft, ChevronRight } from '@lucide/vue'
import { parseWidget } from '@/shared/lib/widgetParser.js'
import '@/assets/css/widget-palette.css'
const props = defineProps({
  source: { type: String, required: true },
  closed: Boolean,
  disabled: Boolean,
  actionHandler: { type: Function, default: null },
  imageLoader: { type: Function, default: null },
  sourceImageLoader: { type: Function, default: null }
})
provide(
  'widgetImageLoader',
  computed(() => props.imageLoader)
)
provide(
  'widgetSourceImageLoader',
  computed(() => props.sourceImageLoader)
)
const feedback = ref('')
const submitting = ref(false)
const submitted = ref(false)
const failed = ref(false)
const preview = ref(null)
const currentImage = computed(() => preview.value?.images[preview.value.index])
const previewNode = computed(() => ({
  ...currentImage.value.node,
  aspectRatio: undefined,
  fit: 'contain',
  caption: undefined
}))

/** 大图按本块阅读顺序切换，图注和标记跟随各自的图片。 */
function openPreview(image) {
  const images = []
  function collect(node, caption) {
    if (typeof node === 'string') return
    if (node.type === 'Image' || node.type === 'Layer') {
      const photo = node.type === 'Layer' ? node.children[0] : node
      images.push({
        node: photo,
        pins: node.type === 'Layer' ? node.children.slice(1) : undefined,
        caption: caption || photo.caption
      })
    } else if (node.type === 'Figure') {
      const text = node.children[1]?.children
        .map((item) => (typeof item === 'string' ? item : item.children.join('')))
        .join('')
      collect(node.children[0], text)
    } else {
      node.children?.forEach((child) => collect(child))
    }
  }
  collect(parsed.value.node)
  const index = images.findIndex((item) => item.node === image)
  if (index >= 0) preview.value = { images, index }
}

watch([() => props.source, () => props.imageLoader, () => props.sourceImageLoader], () => {
  preview.value = null
})
watch(preview, (value, _previous, onCleanup) => {
  if (!value) return
  window.addEventListener('keydown', handlePreviewKeydown)
  onCleanup(() => window.removeEventListener('keydown', handlePreviewKeydown))
})
const parsed = computed(() => {
  if (!props.closed) return { error: '内容未生成完整' }
  try {
    return { node: parseWidget(props.source) }
  } catch (error) {
    return { error: error.message }
  }
})

/** 图片预览的方向键只切换当前图片组。 */
function handlePreviewKeydown(event) {
  if (!preview.value) return
  if (event.key === 'Escape') {
    event.preventDefault()
    preview.value = null
    return
  }
  const index = preview.value.index
  if (event.key === 'ArrowLeft' && index > 0) {
    event.preventDefault()
    preview.value.index--
  } else if (event.key === 'ArrowRight' && index < preview.value.images.length - 1) {
    event.preventDefault()
    preview.value.index++
  }
}

/** 同一块的追问共用一次提交，接收后仍可切换图例和预览图片。 */
async function handleAction(action) {
  if (props.disabled || submitting.value || submitted.value || action?.type !== 'send_message')
    return
  if (!props.actionHandler) {
    feedback.value = '请在会话中使用此组件'
    return
  }
  failed.value = false
  submitting.value = true
  feedback.value = '正在发送…'
  try {
    const accepted = await props.actionHandler({ ...action, onAccepted: confirmSent })
    if (accepted === true) confirmSent()
    else if (!submitted.value) throw new Error('未能发送，请检查会话状态后重试。')
  } catch (error) {
    if (!submitted.value) {
      failed.value = true
      feedback.value = error?.message || '发送失败，请重试。'
    }
  } finally {
    submitting.value = false
  }
}

/** 现有输入链路重试成功后，同步原组件的接收反馈。 */
function confirmSent() {
  submitted.value = true
  failed.value = false
  feedback.value = '已发送'
}
</script>

<style lang="less">
.widget-image-viewer.ant-modal-wrap {
  background: var(--color-bg-container);

  .ant-modal {
    top: 0;
    width: 100% !important;
    max-width: none;
    margin: 0;
    padding: 0;
  }

  .ant-modal-content {
    height: 100dvh;
    padding: 0;
    border-radius: 0;
    box-shadow: none;
    background: transparent;
  }

  .ant-modal-body {
    height: 100%;
  }
}

.widget-viewer-layout {
  display: grid;
  grid-template-rows: 64px minmax(0, 1fr) auto;
  height: 100%;
  color: var(--gray-900);
}

.widget-viewer-toolbar {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  padding: 0 20px;
}

.widget-viewer-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  padding: 0;
  border: 1px solid var(--gray-200);
  border-radius: 50%;
  background: var(--color-bg-container);
  color: var(--gray-900);
  cursor: pointer;

  &:hover:not(:disabled) {
    background: var(--gray-50);
  }
  &:disabled {
    opacity: 0.3;
    cursor: default;
  }
  &:focus-visible {
    outline: 2px solid var(--widget-accent);
    outline-offset: 3px;
  }
}

.widget-viewer-stage {
  position: relative;
  min-height: 0;
  padding: 0 84px;

  .yuxi-widget.widget-image-preview {
    display: flex;
    align-items: center;
    justify-content: center;
    height: 100%;
    margin: 0;

    .widget-image {
      display: flex;
      align-items: center;
      justify-content: center;
      height: 100%;
      border-radius: 0;
      background: transparent;
    }

    .widget-image img {
      width: 100%;
      height: 100%;
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
    }
  }
}

.widget-viewer-previous,
.widget-viewer-next {
  position: absolute;
  top: 50%;
  transform: translateY(-50%);
}
.widget-viewer-previous {
  left: 20px;
}
.widget-viewer-next {
  right: 20px;
}

.widget-viewer-caption {
  margin: 0;
  max-height: 20vh;
  padding: 12px 24px;
  overflow: auto;
  overflow-wrap: anywhere;
  color: var(--gray-600);
  font-size: 13px;
  text-align: center;
}

@media (max-width: 600px) {
  .widget-viewer-toolbar {
    padding: 0 12px;
  }
  .widget-viewer-stage {
    padding: 0 12px;
  }
  .widget-viewer-previous {
    left: 12px;
  }
  .widget-viewer-next {
    right: 12px;
  }
}

.yuxi-widget {
  margin: 16px 0;
  min-width: 0;
  max-width: 100%;
  color: var(--gray-900);
  font-size: 14px;
  line-height: 1.5;
  overflow-wrap: anywhere;

  .widget-notice {
    margin: 6px 0 0;
    color: var(--widget-muted);
    font-size: 13px;
  }
  .widget-submit-error,
  .widget-error p {
    color: var(--color-error-700);
  }
  .widget-error {
    font-size: 13px;
    p {
      margin: 0 0 6px;
    }
    summary {
      cursor: pointer;
      color: var(--widget-muted);
    }
    pre {
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      max-height: 320px;
      overflow: auto;
    }
  }
}
</style>
