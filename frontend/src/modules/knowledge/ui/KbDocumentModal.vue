<template>
  <FileDetailModal
    v-if="useFileDetail"
    v-model:open="open"
    :kb-id="document.kb_id"
    :file-id="document.file_id"
    :chunk-id="document.chunk_id"
    :start-line="document.start_line"
    :end-line="document.end_line"
  />
  <a-modal
    v-else
    v-model:open="open"
    :wrap-props="{ 'aria-label': document.title, 'aria-modal': true }"
    :closable="false"
    :footer="null"
    :width="900"
    destroy-on-close
  >
    <ExternalDocumentReader
      v-if="open"
      :kb-id="document.kb_id"
      :file-id="document.file_id"
      :title="document.title"
      :start-line="document.start_line"
      :end-line="document.end_line"
      @close="open = false"
    />
  </a-modal>
</template>

<script setup>
import { computed, watch } from 'vue'
import { useUserStore } from '@/modules/identity'
import ExternalDocumentReader from './ExternalDocumentReader.vue'
import FileDetailModal from './FileDetailModal.vue'

const props = defineProps({ document: { type: Object, required: true } })
const open = defineModel('open', { type: Boolean, default: false })
const userStore = useUserStore()
// 文件详情请求管理接口。普通读者和只读连接共用正文阅读器，每次打开都重新取文。
const useFileDetail = computed(() => Boolean(props.document.supports_documents && userStore.isAdmin))

// 切换账号、角色或部门时关闭原文，再次打开由服务端重新校验权限。
watch(() => userStore.accessIdentity, () => { open.value = false }, { flush: 'sync' })
</script>
