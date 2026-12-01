<template>
  <div class="media-file-preview">
    <component
      :is="type"
      v-if="url"
      v-show="!failed"
      ref="player"
      :src="url"
      :aria-label="type === 'audio' ? '音频预览' : '视频预览'"
      :playsinline="type === 'video'"
      controls
      preload="metadata"
      @error="failed = true"
    />
    <p v-if="failed || !url" role="alert">无法播放此文件，文件可能已损坏或浏览器不支持其编码。请下载后查看。</p>
  </div>
</template>

<script setup>
import { onBeforeUnmount, ref } from 'vue'

defineProps({
  type: { type: String, required: true },
  url: { type: String, default: '' }
})

const player = ref(null)
const failed = ref(false)

onBeforeUnmount(() => {
  if (!player.value) return
  // 预览退出时中止浏览器解码，缓存仍持有对象 URL。
  player.value.pause()
  player.value.removeAttribute('src')
  player.value.load()
})
</script>

<style scoped>
.media-file-preview {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
  min-height: 72px;
  padding: 16px;
}

audio {
  width: 100%;
  max-width: 480px;
}

video {
  display: block;
  max-width: 100%;
  max-height: min(100%, 75vh);
  border-radius: 6px;
}

p {
  margin: 0;
  color: var(--color-error-700);
  text-align: center;
}
</style>
