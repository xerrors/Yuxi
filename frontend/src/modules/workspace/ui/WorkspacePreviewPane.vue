<template>
  <section ref="reader" class="workspace-preview-pane" aria-label="文件预览" tabindex="-1">
    <!-- 切到设备页时文件面板仍在。关闭编辑权限让编辑器清空已放弃的修改。 -->
    <AgentFilePreview
      ref="editor"
      :before-cancel="confirmLeave"
      :file="file"
      :file-path="filePath"
      :active="active"
      :show-download="true"
      :show-close="true"
      :full-height="true"
      :editable="editable && active"
      :saving="saving"
      container-class="workspace-preview-container"
      content-class="workspace-preview-content"
      @download="$emit('download')"
      @close="$emit('close')"
      @save="$emit('save', $event)"
    />
    <a-modal
      :open="Boolean(pendingConfirmation)"
      :title="`放弃对「${filePath}」的修改？`"
      ok-text="放弃并离开"
      ok-type="danger"
      cancel-text="继续编辑"
      @ok="resolveLeaveConfirmation(true)"
      @cancel="resolveLeaveConfirmation(false)"
    >
      文件尚未保存，离开后无法恢复本次修改。
    </a-modal>
  </section>
</template>

<script setup>
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router'
import AgentFilePreview from '@/modules/session/ui/workspace/AgentFilePreview.vue'

const props = defineProps({
  file: { type: Object, required: true },
  filePath: { type: String, default: '' },
  active: { type: Boolean, default: true },
  editable: { type: Boolean, default: false },
  saving: { type: Boolean, default: false }
})

defineEmits(['close', 'download', 'save'])

const reader = ref(null)
const editor = ref(null)
const pendingConfirmation = shallowRef(null)

defineExpose({ confirmLeave })
onBeforeRouteLeave(confirmLeave)
onBeforeRouteUpdate(to => {
  if (to.query.open || to.query.tab === 'devices') return confirmLeave()
  return true
})
onMounted(() => {
  reader.value?.focus({ preventScroll: true })
  window.addEventListener('beforeunload', warnBeforeUnload)
})
onBeforeUnmount(() => {
  resolveLeaveConfirmation(false)
  window.removeEventListener('beforeunload', warnBeforeUnload)
})

/** 正文只留在当前编辑框。取消离开或保存失败时，用户可以继续修改。 */
function confirmLeave() {
  if (pendingConfirmation.value || props.saving) return false
  if (!editor.value?.draftChanged) return true
  return new Promise(resolve => {
    pendingConfirmation.value = resolve
  })
}

function resolveLeaveConfirmation(allowLeave) {
  pendingConfirmation.value?.(allowLeave)
  pendingConfirmation.value = null
}

function warnBeforeUnload(event) {
  if (!editor.value?.draftChanged) return
  event.preventDefault()
  event.returnValue = ''
}
</script>

<style scoped lang="less">
.workspace-preview-pane {
  min-width: 0;
  min-height: 0;
  background: var(--gray-0);
  overflow: hidden;
}

:deep(.workspace-preview-container) {
  height: 100%;
  border-radius: 0;
}

:deep(.workspace-preview-container .file-path-title) {
  color: var(--gray-900);
  font-weight: 500;
}

:deep(.workspace-preview-content) {
  flex: 1 1 auto;
  max-height: none;
  min-height: 0;
}

:deep(.workspace-preview-content .html-preview),
:deep(.workspace-preview-content .pdf-preview),
:deep(.workspace-preview-content .office-preview) {
  display: block;
  height: 100%;
  min-height: 100%;
}
</style>
