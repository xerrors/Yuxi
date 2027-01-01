<template>
  <a-modal :open="visible" title="添加文件" width="800px" @cancel="handleCancel">
    <template #footer>
      <div class="footer-container">
        <a-button type="link" class="help-link-btn" @click="openDocLink">
          <CircleHelp :size="14" /> 文档处理说明
        </a-button>
        <div class="footer-buttons">
          <a-button key="back" @click="handleCancel">取消</a-button>
          <a-button
            key="submit"
            type="primary"
            @click="chunkData"
            :loading="chunkLoading"
            :disabled="!canSubmit"
          >
            添加到知识库
          </a-button>
        </div>
      </div>
    </template>

    <div v-if="uploadVisit" class="add-files-content">
      <!-- 1. 顶部操作栏 -->
      <div class="top-action-bar">
        <div class="mode-switch">
          <a-segmented
            v-model:value="uploadMode"
            :options="uploadModeOptions"
            class="custom-segmented"
          />
        </div>
        <div class="auto-index-toggle">
          <a-checkbox v-model:checked="autoIndex">上传后自动入库</a-checkbox>
        </div>
      </div>

      <!-- 2. 配置面板 -->
      <div
        class="settings-panel"
        v-if="folderTreeData.length > 0 || uploadMode !== 'url' || autoIndex"
      >
        <!-- 第一行：存储位置 + OCR 引擎 -->
        <div
          class="setting-row"
          v-if="folderTreeData.length > 0 || uploadMode !== 'url'"
          :class="{ 'two-cols': uploadMode !== 'url' && folderTreeData.length > 0 }"
        >
          <div class="col-item" v-if="folderTreeData.length > 0">
            <div class="setting-label">存储位置</div>
            <div class="setting-content flex-row">
              <a-tree-select
                v-model:value="selectedFolderId"
                show-search
                class="folder-select"
                :dropdown-style="{ maxHeight: '400px', overflow: 'auto' }"
                placeholder="选择目标文件夹（默认为根目录）"
                allow-clear
                tree-default-expand-all
                :tree-data="folderTreeData"
                tree-node-filter-prop="title"
              >
              </a-tree-select>
            </div>
            <p class="param-description">选择文件保存的目标文件夹</p>
          </div>
          <div class="col-item" v-if="uploadMode !== 'url'">
            <div class="setting-label">OCR 引擎（仅应用于 PDF/图片文件）</div>
            <div class="setting-content">
              <OCRSelector
                v-if="visible"
                v-model="processingParams.ocr_engine"
                :disabled="chunkLoading"
                @change="ocrEngineTouched = true"
                @options-loaded="handleOcrOptionsLoaded"
              />
            </div>
          </div>
        </div>

        <!-- 第二行：自动入库配置 (仅在开启时显示) -->
        <div class="setting-row" v-if="autoIndex">
          <div class="col-item">
            <div class="setting-label">入库参数配置</div>
            <div class="setting-content">
              <ChunkParamsConfig
                :temp-chunk-params="indexParams"
                :allow-preset-follow-default="true"
                :knowledge-base-preset-id="
                  store.knowledgeBase?.additional_params?.chunk_preset_id || 'general'
                "
              />
            </div>
          </div>
        </div>
      </div>

      <!-- PDF/图片OCR提醒 (Alert样式优化) -->
      <div v-if="hasPdfOrImageFiles && !isOcrEnabled" class="inline-alert warning">
        <Info :size="16" />
        <span>检测到PDF或图片文件，建议启用 OCR 以提取文本内容</span>
      </div>

      <!-- 文件上传区域 -->
      <div class="upload-area" v-if="uploadMode === 'file' || uploadMode === 'folder'">
        <a-upload-dragger
          :key="uploadBatch"
          class="custom-dragger"
          :file-list="fileList"
          name="file"
          :multiple="true"
          :directory="uploadMode === 'folder'"
          :disabled="chunkLoading || !acceptedFileTypes"
          :show-upload-list="!showAggregateProgress"
          :accept="acceptedFileTypes"
          :before-upload="beforeUpload"
          :customRequest="customRequest"
          :onChange="handleFileUpload"
        >
          <p class="ant-upload-text">点击或将文件拖拽到此处</p>
          <p class="ant-upload-hint">支持类型: {{ uploadHint }}</p>
          <div class="zip-tip" v-if="hasZipFiles">📦 ZIP包将自动解压提取 Markdown 与图片</div>
        </a-upload-dragger>

        <div v-if="showAggregateProgress" class="upload-progress-card">
          <div class="progress-header">
            <div class="progress-header-left">
              <div class="progress-title">上传进度</div>
              <div class="progress-stats inline-in-header">
                <div class="stat-pill">总计 {{ totalUploadCount }}</div>
                <div class="stat-pill uploading" v-if="uploadingUploadCount > 0">
                  上传中 {{ uploadingUploadCount }}
                </div>
                <div class="stat-pill queued" v-if="queuedUploadCount > 0">
                  排队 {{ queuedUploadCount }}
                </div>
                <div class="stat-pill error" v-if="failedUploadCount > 0">
                  失败 {{ failedUploadCount }}
                </div>
              </div>
            </div>
            <div class="progress-header-right">
              <div class="progress-percent">{{ overallUploadProgress }}%</div>
              <a-button
                type="text"
                size="small"
                class="toggle-progress-btn"
                @click="progressExpanded = !progressExpanded"
              >
                <span>{{ progressExpanded ? '收起' : '展开' }}</span>
                <ChevronUp v-if="progressExpanded" :size="14" />
                <ChevronDown v-else :size="14" />
              </a-button>
            </div>
          </div>

          <div v-if="progressExpanded" class="progress-details">
            <div class="details-list" v-if="failedDetailItems.length > 0">
              <div v-for="item in failedDetailItems" :key="item.uid" class="detail-row">
                <span class="detail-name" :title="item.name">{{ item.name }}</span>
                <span class="detail-error" :title="item.errorText">{{ item.errorText }}</span>
              </div>
            </div>

            <div class="progress-tip" v-else>当前无失败文件。</div>

            <div class="progress-tip" v-if="hasPendingUploads">
              最多同时上传 {{ MAX_UPLOAD_CONCURRENCY }} 个文件，其余文件按顺序排队。
            </div>
            <div class="progress-tip" v-else>上传队列已完成，可点击“添加到知识库”继续下一步。</div>
          </div>
        </div>
      </div>

      <!-- 个人空间文件选择区域 -->
      <div class="workspace-area" v-if="uploadMode === 'workspace'">
        <div class="workspace-import-summary">
          已选 {{ selectedWorkspacePaths.length }} 个文件 · 导入后不保留目录层级
        </div>
        <WorkspacePathPicker
          v-model="selectedWorkspacePaths"
          selection-mode="files"
          :active="visible && uploadMode === 'workspace'"
          :disabled="chunkLoading"
          :is-file-selectable="isWorkspaceFileSelectable"
          @loading-change="workspaceLoading = $event"
        />
      </div>

      <!-- URL 输入区域 -->
      <div class="url-area" v-if="uploadMode === 'url'">
        <div class="url-input-wrapper">
          <a-textarea
            v-model:value="newUrl"
            placeholder="输入 URL，一行一个&#10;https://site1.com&#10;https://site2.com"
            :auto-size="{ minRows: 4, maxRows: 8 }"
            class="url-input"
            @keydown.enter.ctrl="handleFetchUrls"
          />
          <div class="url-actions">
            <span class="url-hint">
              支持批量粘贴，自动过滤空行。
              <span class="warning-text">超级管理员可在安全设置中配置域名白名单</span>
            </span>
            <a-button
              type="primary"
              @click="handleFetchUrls"
              class="add-url-btn"
              :loading="fetchingUrls"
              :disabled="!newUrl.trim()"
            >
              加载 URLs
            </a-button>
          </div>
        </div>
        <div class="url-list" v-if="urlList.length > 0">
          <div v-for="(item, index) in urlList" :key="index" class="url-item">
            <div class="url-icon-wrapper">
              <Link v-if="item.status === 'success'" :size="14" class="url-icon success" />
              <Info
                v-else-if="item.status === 'error'"
                :size="14"
                class="url-icon error"
                :title="item.error"
              />
              <RotateCw v-else :size="14" class="url-icon spinning" />
            </div>
            <div class="url-content">
              <span class="url-text" :title="item.url">{{ item.url }}</span>
              <span v-if="item.status === 'error'" class="url-error-msg">{{ item.error }}</span>
            </div>
            <a-button type="text" size="small" class="remove-url-btn" @click="removeUrl(index)">
              <X :size="14" />
            </a-button>
          </div>
        </div>
        <div class="url-empty-tip" v-else>
          <Info :size="16" />
          <span>输入 URL 后点击加载，系统将自动抓取网页内容</span>
        </div>
      </div>
    </div>
  </a-modal>
</template>

<script setup>
import { ref, computed, reactive, onBeforeUnmount, toRef, watch, h } from 'vue'
import { message, Upload } from 'ant-design-vue'
import { useUserStore } from '@/modules/identity'
import { useKnowledgeBaseStore } from '@/modules/knowledge/model/knowledgeBase'
import { fileApi } from '@/apis/knowledge_api'
import {
  FileUp,
  FolderUp,
  FolderOpen,
  RotateCw,
  CircleHelp,
  Info,
  Link,
  X,
  ChevronDown,
  ChevronUp
} from '@lucide/vue'
import { buildChunkParamsPayload } from '@/modules/knowledge/model/chunkUtils'
import {
  buildUploadParams,
  collectUploadMetadata,
  isHiddenUploadPath,
  shouldAcceptUploadFile
} from '@/modules/knowledge/model/uploadMetadata'
import {
  MAX_UPLOAD_CONCURRENCY,
  useKnowledgeUploadQueue
} from '@/modules/knowledge/model/useKnowledgeUploadQueue'
import ChunkParamsConfig from '@/modules/knowledge/ui/ChunkParamsConfig.vue'
import OCRSelector from '@/modules/settings/ui/OCRSelector.vue'
import WorkspacePathPicker from '@/modules/workspace/ui/WorkspacePathPicker.vue'

const props = defineProps({
  visible: {
    type: Boolean,
    default: false
  },
  folderTree: {
    type: Array,
    default: () => []
  },
  currentFolderId: {
    type: String,
    default: null
  },
  mode: {
    type: String,
    default: 'file'
  }
})

const emit = defineEmits(['update:visible', 'success'])

const store = useKnowledgeBaseStore()

// 文件夹选择相关
const selectedFolderId = ref(null)
const folderTreeData = computed(() => {
  // 转换 folderTree 数据为 TreeSelect 需要的格式
  const transformData = (nodes) => {
    return nodes
      .map((node) => {
        if (!node.is_folder) return null
        return {
          title: node.filename,
          value: node.file_id,
          key: node.file_id,
          children: node.children ? transformData(node.children).filter(Boolean) : []
        }
      })
      .filter(Boolean)
  }
  return transformData(props.folderTree)
})

const DEFAULT_SUPPORTED_TYPES = ['.docx', '.jpeg', '.jpg', '.md', '.pdf', '.txt']
const supportedFileTypes = ref([])
const acceptedFileTypes = computed(() => supportedFileTypes.value.join(','))
const uploadHint = computed(() => supportedFileTypes.value.join(', ') || '加载中...')

const normalizeExtensions = (extensions) => {
  if (!Array.isArray(extensions)) {
    return []
  }
  const normalized = extensions
    .map((ext) => (typeof ext === 'string' ? ext.trim().toLowerCase() : ''))
    .filter((ext) => ext.length > 0)
    .map((ext) => (ext.startsWith('.') ? ext : `.${ext}`))

  return normalized.sort()
}

const isSupportedExtension = (fileName) => {
  if (!supportedFileTypes.value.length) return false
  if (!fileName) return true
  const lastDotIndex = fileName.lastIndexOf('.')
  if (lastDotIndex === -1) {
    return false
  }
  const ext = fileName.slice(lastDotIndex).toLowerCase()
  return supportedFileTypes.value.includes(ext)
}

const isSupportedUploadFile = (file) => shouldAcceptUploadFile(file, isSupportedExtension)

const loadSupportedFileTypes = async () => {
  let extensions = DEFAULT_SUPPORTED_TYPES
  try {
    const data = await fileApi.getSupportedFileTypes()
    const configured = normalizeExtensions(data?.file_types)
    if (configured.length) extensions = configured
  } catch (error) {
    console.error('获取支持的文件类型失败:', error)
    if (visible.value && uploadVisit.value) {
      message.warning('获取支持的文件类型失败，已使用默认配置')
    }
  }
  supportedFileTypes.value = [...new Set([...extensions, '.zip'])]
}

const visible = toRef(props, 'visible')
const uploadVisit = ref(null)
const pendingSubmission = ref(null)
const kbId = computed(() => (uploadVisit.value?.() ? store.kbId : null))
const chunkLoading = computed(() => !!pendingSubmission.value || store.state.chunkLoading)

// 上传模式
const uploadMode = ref('file')

// 文件列表
const uploadBatch = ref(0)
const fileList = ref([])
const {
  validFileList,
  uploadTaskStatus,
  totalUploadCount,
  queuedUploadCount,
  uploadingUploadCount,
  successUploadCount,
  failedUploadCount,
  hasPendingUploads,
  overallUploadProgress,
  showAggregateProgress,
  customRequest,
  reset: resetUploadQueue
} = useKnowledgeUploadQueue({
  fileList,
  isSupportedFile: isSupportedUploadFile,
  getKbId: () => kbId.value,
  getUploadUrl: fileApi.getUploadUrl,
  getAuthHeaders: useUserStore().getAuthHeaders
})
const progressExpanded = ref(false)

const failedDetailItems = computed(() => {
  return validFileList.value
    .map((file) => {
      const uid = file.uid
      const rawStatus = uploadTaskStatus.value[uid] || file.status || 'unknown'
      const detail = file?.response?.detail || file?.error?.message || ''
      const relativePath = file?.webkitRelativePath || file?.originFileObj?.webkitRelativePath
      return {
        uid,
        name: relativePath || file.name || '未命名文件',
        status: rawStatus,
        errorText: detail || '上传失败'
      }
    })
    .filter((item) => item.status === 'error')
})

const canSubmit = computed(() => {
  if (uploadMode.value === 'url') {
    return urlList.value.some((item) => item.status === 'success')
  }
  if (!supportedFileTypes.value.length) return false
  if (uploadMode.value === 'workspace') {
    return selectedWorkspacePaths.value.length > 0 && !workspaceLoading.value
  }
  return successUploadCount.value > 0 && !hasPendingUploads.value
})

const uploadModeOptions = computed(() => [
  {
    value: 'file',
    label: h('div', { class: 'segmented-option' }, [
      h(FileUp, { size: 16, class: 'option-icon' }),
      h('span', { class: 'option-text' }, '上传文件')
    ])
  },
  {
    value: 'folder',
    label: h('div', { class: 'segmented-option' }, [
      h(FolderUp, { size: 16, class: 'option-icon' }),
      h('span', { class: 'option-text' }, '上传文件夹')
    ])
  },
  {
    value: 'url',
    label: h('div', { class: 'segmented-option' }, [
      h(Link, { size: 16, class: 'option-icon' }),
      h('span', { class: 'option-text' }, '解析 URL')
    ])
  },
  {
    value: 'workspace',
    label: h('div', { class: 'segmented-option' }, [
      h(FolderOpen, { size: 16, class: 'option-icon' }),
      h('span', { class: 'option-text' }, '个人空间')
    ])
  }
])

// URL 列表
const urlList = ref([])
const newUrl = ref('')
const fetchingUrls = computed(() => urlList.value.some((item) => item.status === 'fetching'))

// URL 相关功能
const isValidUrl = (string) => {
  try {
    const url = new URL(string)
    return url.protocol === 'http:' || url.protocol === 'https:'
  } catch {
    return false
  }
}

const fetchSingleUrlItem = async (item) => {
  try {
    const res = await fileApi.fetchUrl(item.url, kbId.value)
    item.status = 'success'
    item.data = res
  } catch (error) {
    if (!urlList.value.includes(item)) return
    console.error('Failed to fetch URL:', error)
    item.status = 'error'

    const detailData = error.response?.data?.detail
    const detailMessage =
      (typeof detailData === 'string' ? detailData : detailData?.message) || error.message || ''
    item.error = detailMessage || '加载失败'
  }
}

const handleFetchUrls = async () => {
  const text = newUrl.value
  if (!text || !visible.value || !kbId.value) return

  const lines = text
    .split(/[\r\n]+/)
    .map((l) => l.trim())
    .filter((l) => l)
  if (lines.length === 0) return

  const newItems = []
  for (const url of lines) {
    if (!isValidUrl(url)) {
      continue
    }
    if (urlList.value.some((u) => u.url === url)) continue

    const item = reactive({ url, status: 'fetching', data: null, error: '' })
    urlList.value.push(item)
    newItems.push(item)
  }

  if (newItems.length === 0) {
    message.warning('没有检测到有效的新 URL')
    return
  }

  newUrl.value = '' // 清空输入框
  await Promise.all(newItems.map(fetchSingleUrlItem))
}

const removeUrl = (index) => {
  urlList.value.splice(index, 1)
}

// 个人空间文件选择
const workspaceLoading = ref(false)
const selectedWorkspacePaths = ref([])
const isWorkspaceFileSelectable = (entry) => isSupportedExtension(entry.name || entry.path)

const ocrEngineTouched = ref(false)

// 解析参数
const processingParams = ref({
  ocr_engine: ''
})

// 自动入库相关
const autoIndex = ref(false)
const indexParams = ref({
  chunk_preset_id: '',
  chunk_parser_config: {}
})

// 计算属性：是否启用了OCR
const isOcrEnabled = computed(() => {
  return processingParams.value.ocr_engine !== 'disable'
})

// 计算属性：是否有PDF或图片文件
const hasPdfOrImageFiles = computed(() => {
  if (validFileList.value.length === 0) {
    return false
  }

  const pdfExtensions = ['.pdf']
  const imageExtensions = ['.jpg', '.jpeg', '.png', '.bmp', '.tiff', '.tif', '.gif', '.webp']
  const ocrExtensions = [...pdfExtensions, ...imageExtensions]

  return validFileList.value.some((file) => {
    if (file.status !== 'done') {
      return false
    }

    const filePath = file.response?.file_path || file.name
    if (!filePath) {
      return false
    }

    const ext = filePath.substring(filePath.lastIndexOf('.')).toLowerCase()
    return ocrExtensions.includes(ext)
  })
})

// 计算属性：是否有ZIP文件
const hasZipFiles = computed(() => {
  if (validFileList.value.length === 0) {
    return false
  }

  return validFileList.value.some((file) => {
    if (file.status !== 'done') {
      return false
    }

    const filePath = file.response?.file_path || file.name
    if (!filePath) {
      return false
    }

    const ext = filePath.substring(filePath.lastIndexOf('.')).toLowerCase()
    return ext === '.zip'
  })
})

const ocrEngineOptions = ref([])

const handleOcrOptionsLoaded = (data) => {
  const engines = Array.isArray(data?.engines) ? data.engines : []
  ocrEngineOptions.value = engines
    .filter((engine) => engine.engine_id !== 'disable')
    .map((engine) => ({ value: engine.engine_id }))
  if (!ocrEngineTouched.value) {
    processingParams.value.ocr_engine = data?.default_engine || ''
  }
}

// 选择必须来自服务端目录；不把选项存在解释为服务健康。
const validateOcrSelection = () => {
  if (!processingParams.value.ocr_engine) {
    message.error('OCR 引擎选项尚未加载，请稍后重试')
    return false
  }
  if (!isOcrEnabled.value) {
    return true
  }

  if (
    !ocrEngineOptions.value.some((option) => option.value === processingParams.value.ocr_engine)
  ) {
    message.error('OCR 引擎选项尚未加载，请稍后重试')
    return false
  }

  return true
}

const handleCancel = () => {
  pendingSubmission.value = null
  emit('update:visible', false)
}

const clearSelection = () => {
  pendingSubmission.value = null
  uploadBatch.value += 1
  fileList.value = []
  urlList.value = []
  newUrl.value = ''
  selectedWorkspacePaths.value = []
  resetUploadQueue()
  progressExpanded.value = false
}

watch(uploadMode, clearSelection, { flush: 'sync' })

watch(
  visible,
  (open) => {
    pendingSubmission.value = null
    if (!open) return
    uploadVisit.value = store.captureKnowledgeBaseVisit()
    ocrEngineTouched.value = false
    ocrEngineOptions.value = []
    processingParams.value.ocr_engine = ''
    selectedFolderId.value = props.currentFolderId
    uploadMode.value = props.mode
  },
  { immediate: true }
)

// 文件类型由部署决定。只在本次挂载首次选择文件时读取，URL 抓取不依赖该接口。
const needsFileTypes = () => visible.value && uploadMode.value !== 'url'
watch(needsFileTypes, loadSupportedFileTypes, { immediate: needsFileTypes(), once: true })

// 同一次访问内取消可保留草稿。切库或身份变化时，旧队列和暂存路径不能复用。
watch(
  () => uploadVisit.value?.(),
  (current) => {
    if (current !== false) return
    uploadVisit.value = null
    clearSelection()
    selectedFolderId.value = null
    autoIndex.value = false
    indexParams.value = { chunk_preset_id: '', chunk_parser_config: {} }
    if (visible.value) handleCancel()
  },
  { flush: 'sync' }
)

onBeforeUnmount(() => {
  uploadVisit.value = null
  clearSelection()
})

const beforeUpload = (file) => {
  const relativePath = file?.webkitRelativePath || file?.originFileObj?.webkitRelativePath
  if (isHiddenUploadPath(file?.name, relativePath)) {
    return Upload.LIST_IGNORE
  }
  if (!isSupportedExtension(file?.name)) {
    if (uploadMode.value !== 'folder' && supportedFileTypes.value.length) {
      message.error(`不支持的文件类型：${file?.name || '未知文件'}`)
    }
    return Upload.LIST_IGNORE
  }
  return true
}

// 组件卸载后，Ant 仍可能返回旧目录的文件列表。每批只接收自己的回调。
const handleFileUpload = computed(() => {
  const batch = uploadBatch.value
  return ({ file, fileList: next }) => {
    if (batch !== uploadBatch.value) return
    fileList.value = next
    if (file?.status !== 'error') return
    const detail = file.response?.detail || file.error?.message || ''
    message.error(
      (typeof detail === 'string' ? detail : detail.message) || `文件上传失败：${file.name}`
    )
  }
})

const openDocLink = () => {
  window.open(
    'https://xerrors.github.io/Yuxi/advanced/document-processing.html',
    '_blank',
    'noopener'
  )
}

// URL 抓取成功后已经是暂存文件，保留每个网页的预处理信息。
const collectUrlFiles = () => {
  const items = []
  const preprocessed = {}
  for (const { status, data } of urlList.value) {
    if (status !== 'success' || !data?.file_path) continue
    const path = data.file_path
    items.push(path)
    preprocessed[path] = {
      path,
      content_hash: data.content_hash,
      filename: data.filename,
      file_size: data.size
    }
  }
  return { items, preprocessed }
}

/** 关窗保留草稿。提交成功后只移除当时提交的条目，重开后新增的同名文件仍可用。 */
function captureSubmittedSelection(mode, items) {
  const batch = uploadBatch.value
  const list = mode === 'workspace' ? selectedWorkspacePaths : mode === 'url' ? urlList : fileList
  const paths = new Set(items)
  const submitted = new Set(list.value.filter((entry) => {
    if (mode === 'workspace') return true
    const data = mode === 'url' ? entry.data : entry.response
    return paths.has(data?.file_path)
  }))
  return () => {
    if (batch === uploadBatch.value) list.value = list.value.filter((entry) => !submitted.has(entry))
  }
}

const chunkData = async () => {
  if (!visible.value || chunkLoading.value) return
  if (!kbId.value) {
    message.error('请先选择知识库')
    return
  }

  const mode = uploadMode.value
  if (mode !== 'url' && !validateOcrSelection()) return
  if (mode === 'workspace' && !selectedWorkspacePaths.value.length) {
    message.error('请先选择个人空间文件')
    return
  }

  // 每次提交只处理发起时的目录和参数。关窗、换模式或切库后，旧请求不能再操作弹窗。
  const visit = store.captureKnowledgeBaseVisit()
  pendingSubmission.value = visit
  const isCurrent = () => pendingSubmission.value === visit && visible.value && visit()
  const parentId = selectedFolderId.value
  let params = { ...processingParams.value }
  try {
    if (autoIndex.value) {
      params.auto_index = true
      Object.assign(params, buildChunkParamsPayload(indexParams.value))
    }

    let items
    if (mode === 'url') {
      const files = collectUrlFiles()
      if (!files.items.length) {
        message.error('请添加并等待至少一个 URL 解析成功')
        return
      }
      items = files.items
      params._preprocessed_map = files.preprocessed
    } else {
      let files = validFileList.value
      if (mode === 'workspace') {
        const result = await fileApi.importWorkspaceFiles(kbId.value, [
          ...selectedWorkspacePaths.value
        ])
        if (!isCurrent()) return
        // 个人空间只返回已暂存的文件，不保留原目录层级。
        const imported = Array.isArray(result?.items) ? result.items : []
        files = imported.map((response) => ({ status: 'done', response }))
      }

      const metadata = collectUploadMetadata(files)
      items = metadata.items
      if (!items.length) {
        message.error(mode === 'workspace' ? '个人空间文件导入失败' : '请先上传文件')
        return
      }
      if (
        params.ocr_engine === 'disable' &&
        items.some((path) => /\.(jpe?g|png|bmp|tiff?)$/i.test(path))
      ) {
        message.error({
          content: '检测到图片文件，必须启用 OCR 才能提取文本内容。',
          duration: 5
        })
        return
      }
      params = buildUploadParams(params, metadata)
    }

    const removeSubmitted = captureSubmittedSelection(mode, items)
    const accepted = await store.addFiles({ items, contentType: 'file', params, parentId })
    if (!accepted) return
    if (!isCurrent()) {
      removeSubmitted()
      return
    }
    clearSelection()
    emit('success')
    handleCancel()
  } catch (error) {
    if (!isCurrent()) return
    const reason =
      mode === 'workspace' ? '个人空间文件导入失败' : mode === 'url' ? 'URL 提交失败' : '文件上传失败'
    console.error(reason, error)
    message.error(reason + ': ' + (error.message || '未知错误'))
  } finally {
    if (pendingSubmission.value === visit) pendingSubmission.value = null
  }
}
</script>

<style lang="less" scoped>
.footer-container {
  display: flex;
  justify-content: space-between;
  align-items: center;
  width: 100%;
}

.footer-buttons {
  display: flex;
  gap: 8px;
}

.add-files-content {
  padding: 8px 0;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* Top Bar */
.top-action-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.auto-index-toggle {
  display: flex;
  align-items: center;
  padding-right: 4px;

  :deep(.ant-checkbox-wrapper) {
    font-size: 13px;
    color: var(--gray-600);
    font-weight: 500;
  }
}

.help-link-btn {
  color: var(--gray-600);
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0;

  &:hover {
    color: var(--main-color);
  }
}

.custom-segmented {
  background-color: var(--gray-100);
  padding: 3px;

  .segmented-option {
    display: flex;
    justify-content: center;
    align-items: center;
    height: 32px;
    .option-text {
      margin-left: 6px;
    }
  }
}

/* Settings Panel */
.settings-panel {
  background-color: var(--gray-50);
  border: 1px solid var(--gray-200);
  border-radius: 8px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.setting-row {
  display: flex;
  flex-direction: column;
  gap: 8px;

  &.two-cols {
    flex-direction: row;
    gap: 20px;
  }

  .col-item {
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0; // Fix flex overflow
  }
}

.setting-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--gray-700);
  display: flex;
  align-items: center;
  gap: 8px;
}

@keyframes spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}

.flex-row {
  display: flex;
  align-items: center;
  width: 100%;
}

.folder-select {
  flex: 1;
}

.param-description {
  font-size: 12px;
  color: var(--gray-400);
  margin: 4px 0 0 0;
  line-height: 1.4;
  display: flex;
  align-items: center;
  gap: 4px;
}

/* Alerts */
.inline-alert {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-radius: 6px;
  font-size: 13px;

  &.warning {
    background: var(--color-warning-50);
    border: 1px solid var(--color-warning-100);
    color: var(--color-warning-700);
  }
}

/* Upload Area */
.upload-area {
  flex: 1;
}

.custom-dragger {
  :deep(.ant-upload-drag) {
    background: var(--gray-0);
    border-radius: 8px;
    border: 1px dashed var(--gray-300);
    transition: all 0.3s;

    &:hover {
      border-color: var(--main-color);
      background: var(--main-50);
    }
  }

  .ant-upload-text {
    font-size: 15px;
    color: var(--gray-800);
    margin-bottom: 4px;
  }

  .ant-upload-hint {
    font-size: 12px;
    color: var(--gray-500);
  }
}

.zip-tip {
  margin-top: 8px;
  font-size: 12px;
  color: var(--color-warning-700);
  background: var(--color-warning-50);
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
}

.upload-progress-card {
  margin-top: 8px;
  border: 1px solid var(--gray-200);
  border-radius: 8px;
  background: var(--gray-50);
  padding: 8px;
}

.progress-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.progress-header-left {
  display: flex;
  flex-direction: row;
  gap: 6px;
  align-items: center;
  min-width: 0;
}

.progress-header-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.progress-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--gray-700);
  white-space: nowrap;
}

.progress-percent {
  font-size: 14px;
  font-weight: 700;
  color: var(--main-600);
}

.progress-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;

  &.inline-in-header {
    gap: 6px;
  }
}

.stat-pill {
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 11px;
  line-height: 1.4;
  border: 1px solid var(--gray-300);
  background: var(--gray-100);
  color: var(--gray-600);

  &.uploading {
    background: var(--main-50);
    border-color: var(--main-200);
    color: var(--main-600);
  }

  &.queued {
    background: var(--gray-100);
    border-color: var(--gray-300);
    color: var(--gray-600);
  }

  &.error {
    background: var(--color-error-50);
    border-color: var(--color-error-100);
    color: var(--color-error-700);
  }
}

.progress-tip {
  margin-top: 6px;
  font-size: 11px;
  color: var(--gray-500);
}

.progress-details {
  border-top: 1px dashed var(--gray-200);
  padding-top: 6px;
}

.details-list {
  max-height: 160px;
  overflow-y: auto;
  border: 1px solid var(--gray-200);
  border-radius: 6px;
  background: var(--gray-0);
}

.detail-row {
  padding: 6px 8px;
  border-bottom: 1px solid var(--gray-100);

  &:last-child {
    border-bottom: none;
  }
}

.detail-name {
  font-size: 11px;
  color: var(--gray-700);
  font-weight: 500;
  display: block;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.detail-error {
  margin-top: 2px;
  font-size: 11px;
  color: var(--color-error-700);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.toggle-progress-btn {
  color: var(--gray-500);
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding-inline: 4px;

  &:hover {
    color: var(--main-600);
    background: var(--gray-100);
  }
}

/* Workspace Area */
.workspace-area {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.workspace-import-summary {
  font-size: 12px;
  color: var(--color-text-secondary);
}

/* URL Area */
.url-area {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.url-input-wrapper {
  width: 100%;
}

.url-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 12px;
  margin-top: 8px;
}

.url-hint {
  font-size: 12px;
  color: var(--gray-500);

  .warning-text {
    color: var(--color-warning-500);
    margin-left: 4px;
  }
}

.url-input {
  width: 100%;
  padding: 10px;
}

.add-url-btn {
  margin-left: 8px;
}

.url-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 300px;
  overflow-y: auto;
}

.url-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  background: var(--gray-50);
  border: 1px solid var(--gray-200);
  border-radius: 6px;
  transition: all 0.2s;

  &:hover {
    background: var(--gray-100);
    border-color: var(--main-300);
  }
}

.url-icon-wrapper {
  display: flex;
  align-items: center;
  flex-shrink: 0;
}

.url-icon {
  color: var(--main-500);

  &.success {
    color: var(--color-success-500);
  }

  &.error {
    color: var(--color-error-500);
    cursor: help;
  }

  &.spinning {
    animation: spin 1s linear infinite;
    color: var(--main-500);
  }
}

.url-content {
  flex: 1;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.url-text {
  font-size: 13px;
  color: var(--gray-700);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.url-error-msg {
  font-size: 11px;
  color: var(--color-error-500);
  margin-top: 2px;
}

.remove-url-btn {
  color: var(--gray-400);
  flex-shrink: 0;

  &:hover {
    color: var(--color-error-500);
  }
}

.url-empty-tip {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 16px;
  background: var(--gray-50);
  border: 1px dashed var(--gray-300);
  border-radius: 8px;
  color: var(--gray-500);
  font-size: 13px;
}

@media (max-width: 768px) {
  .top-action-bar {
    flex-direction: column;
    align-items: stretch;
    gap: 10px;
  }

  .auto-index-toggle {
    padding-right: 0;
  }

  .progress-header {
    flex-direction: column;
    gap: 8px;
  }

  .progress-header-right {
    width: 100%;
    justify-content: space-between;
  }
}
</style>
