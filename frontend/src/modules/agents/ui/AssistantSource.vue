<template>
  <a-modal open centered width="clamp(880px, 68vw, 1120px)" :footer="null" :closable="false" :body-style="{ padding: 0 }" @cancel="$emit('close')">
    <section ref="previewPanel" tabindex="-1" class="source-preview" aria-label="源文件预览">
      <AgentFilePreview
        :file="file" :file-path="filePath" full-height borderless show-close :show-download="false"
        @close="$emit('close')"
      />
    </section>
  </a-modal>
</template>

<script setup>
import { computed, onMounted, shallowRef, watch } from 'vue'
import { getWorkspaceFileContent } from '@/apis/workspace_api'
import { normalizePreviewResponse } from '@/shared/lib/file_preview'
import AgentFilePreview from '@/modules/session/ui/workspace/AgentFilePreview.vue'

const props = defineProps({ path: { type: String, required: true } })
defineEmits(['close'])
const filePath = computed(() => '/' + props.path.replace(/^\/+/, ''))
const file = shallowRef(null)
const previewPanel = shallowRef(null)
// 原文可能先于弹窗入场动画完成渲染，让 Escape 从第一帧就能退出。
onMounted(() => previewPanel.value?.focus({ preventScroll: true }))

watch(filePath, async (path, _, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  file.value = { loading: true }
  try {
    const preview = await normalizePreviewResponse(await getWorkspaceFileContent(path), { path })
    if (active) file.value = preview
  } catch (error) {
    if (active) file.value = { error: error.message || '无法打开文件' }
  }
}, { immediate: true })
</script>

<style scoped>
.source-preview { height: 78vh; }
</style>
