<template>
  <img
    class="file-type-icon"
    :src="iconUrl"
    :style="{ width: `${size}px`, height: `${size}px` }"
    alt=""
    draggable="false"
  />
</template>

<script setup>
import { computed } from 'vue'
import { resolveFileIconUrl } from '@/shared/lib/file_icon'

const props = defineProps({
  // 文件名或路径（目录可 `/` 结尾）
  name: { type: String, default: '' },
  isDir: { type: Boolean, default: false },
  size: { type: Number, default: 16 }
})

const iconUrl = computed(() => resolveFileIconUrl(props.name, { isDir: props.isDir }))
</script>

<style scoped>
.file-type-icon {
  display: inline-block;
  object-fit: contain;
  flex-shrink: 0;
  vertical-align: middle;
}
</style>
