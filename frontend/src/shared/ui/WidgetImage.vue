<template>
  <div
    class="widget-image"
    :class="{
      'has-aspect-ratio': node.aspectRatio,
      'has-pins': pins?.length,
      'is-loading': !loaded && !failed,
      'is-error': failed,
      'is-previewable': canPreview
    }"
    :style="{ aspectRatio: node.aspectRatio, '--widget-image-ratio': naturalAspectRatio }"
    :role="canPreview ? 'button' : undefined"
    :tabindex="canPreview ? 0 : undefined"
    :aria-label="canPreview ? `查看图片：${node.alt}` : undefined"
    @click="openPreview"
    @keydown="handlePreviewKeydown"
    :aria-busy="!loaded && !failed"
  >
    <img
      v-if="src"
      :key="src"
      v-show="!failed"
      :src="src"
      :alt="node.alt"
      :style="{ objectFit: node.fit || 'contain' }"
      loading="lazy"
      referrerpolicy="no-referrer"
      @load="handleLoad"
      @error="failed = true"
    />
    <WidgetPins
      v-if="loaded && !failed && pins?.length && naturalAspectRatio"
      :pins="pins"
      :ratio="naturalAspectRatio"
    />
    <span v-if="loaded && !failed && node.caption" class="widget-image-caption">{{
      node.caption
    }}</span>
    <p v-if="failed" class="widget-image-status" role="alert">图片无法加载：{{ node.alt }}</p>
    <p v-else-if="!loaded" class="widget-image-status" role="status">图片加载中…</p>
  </div>
</template>

<script setup>
import { computed, inject, ref, watch } from 'vue'
import WidgetPins from './WidgetPins.vue'
const props = defineProps({
  node: { type: Object, required: true },
  pins: Array,
  previewable: { type: Boolean, default: true }
})
const emit = defineEmits(['preview'])
const imageLoader = inject('widgetImageLoader', ref(null))
const sourceImageLoader = inject('widgetSourceImageLoader', ref(null))
const src = ref('')
const loaded = ref(false)
const naturalAspectRatio = ref(null)
const failed = ref(false)
const canPreview = computed(() => props.previewable && loaded.value && !failed.value)

function handleLoad({ target }) {
  loaded.value = target.naturalWidth > 0 && target.naturalHeight > 0
  failed.value = !loaded.value
  if (loaded.value) naturalAspectRatio.value = target.naturalWidth / target.naturalHeight
}

/** 只有已加载图片可以打开预览，键盘与指针共用入口。 */
function openPreview(event) {
  if (!canPreview.value) return
  event.currentTarget.focus()
  emit('preview')
}

/** 仅可预览图片接收键盘激活。 */
function handlePreviewKeydown(event) {
  if (canPreview.value && ['Enter', ' '].includes(event.key)) {
    event.preventDefault()
    openPreview(event)
  }
}

watch(
  [
    () => props.node.src,
    () => props.node.path,
    () => (props.node.path !== undefined ? imageLoader.value : null),
    () => (props.node.src !== undefined ? sourceImageLoader.value : null)
  ],
  async ([source, path, loader, sourceLoader], _previous, onCleanup) => {
    let disposed = false
    let objectUrl
    onCleanup(() => {
      disposed = true
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    })
    src.value = ''
    loaded.value = false
    naturalAspectRatio.value = null
    failed.value = false
    try {
      let response
      if (path !== undefined) {
        if (!loader) throw new Error('缺少会话图片读取能力')
        response = await loader(path)
      } else {
        response = sourceLoader ? await sourceLoader(source) : null
        if (!response) {
          if (!disposed) src.value = source
          return
        }
      }
      if (!response.ok) throw new Error('图片读取失败')
      const blob = await response.blob()
      if (disposed) return
      if (!blob.type.startsWith('image/')) throw new Error('文件无法作为图片预览')
      objectUrl = URL.createObjectURL(blob)
      src.value = objectUrl
    } catch {
      if (!disposed) failed.value = true
    }
  },
  { immediate: true }
)
</script>

<style lang="less">
.yuxi-widget .widget-image {
  position: relative;
  width: 100%;
  max-width: 100%;
  margin: 0;
  overflow: hidden;
  border-radius: 16px;

  img {
    display: block;
    width: 100%;
    height: auto;
    max-width: 100%;
  }

  &.has-pins {
    border-radius: 0;
  }

  &.has-aspect-ratio img {
    width: 100%;
    height: 100%;
  }

  &.is-loading,
  &.is-error {
    width: 100%;
    background: var(--widget-subtle);
  }

  &.is-previewable {
    cursor: zoom-in;
  }

  &:focus-visible {
    outline: 2px solid var(--widget-accent);
    outline-offset: -2px;
  }

  .widget-image-caption {
    position: absolute;
    bottom: 10px;
    left: 10px;
    display: block;
    max-width: calc(100% - 20px);
    box-sizing: border-box;
    padding: 3px 8px;
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 999px;
    color: var(--color-text-inverse);
    background: rgba(40, 40, 40, 0.4);
    backdrop-filter: blur(4px);
    font-size: 11px;
    line-height: 1.4;
    pointer-events: none;
    text-align: left;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .widget-image-status {
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 12px 16px;
    margin: 0;
    font-size: 13px;
    color: var(--widget-muted);
  }

  &.has-aspect-ratio .widget-image-status {
    position: absolute;
    inset: 0;
    padding: 16px;
  }
}

.yuxi-widget:not(.widget-image-preview) .widget-image:not(.has-aspect-ratio) {
  max-width: min(100%, calc(400px * var(--widget-image-ratio)));
}

.yuxi-widget:not(.widget-image-preview) .widget-image,
.yuxi-widget:not(.widget-image-preview) .widget-image img {
  max-height: 400px;
}
</style>
