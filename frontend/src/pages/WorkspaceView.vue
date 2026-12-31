<template>
  <div :key="userStore.sessionRevision" class="workspace-view layout-container">
    <input
      ref="uploadInputRef"
      class="upload-input"
      type="file"
      multiple
      @change="handleUploadInputChange"
    />
    <input
      ref="folderUploadInputRef"
      class="upload-input"
      type="file"
      webkitdirectory
      multiple
      @change="handleFolderUploadInputChange"
    />

    <GlobalSearchModal
      v-model:open="fileSearchOpen"
      :modes="['file']"
      default-mode="file"
      :file-search="searchWorkspaceFiles"
      file-placeholder="搜索个人空间文件..."
      file-scope-hint="仅搜索个人空间，不包含知识库文件。"
      @select-file="returnToFiles(handleFileSearchSelect, $event)"
    />

    <SidebarPageLayout>
      <template #sidebar>
        <WorkspaceSidebar
          :active-key="devicesActive ? 'devices' : activeSourceKey"
          :current-path="currentPath"
          :knowledge-bases="knowledgeBases"
          :knowledge-list-status="knowledgeListStatus"
          :current-uid="userStore.uid"
          @select-overview="returnToFiles(selectOverview)"
          @select-personal="returnToFiles(selectWorkspacePath, '/')"
          @select-devices="router.push({ path: route.path, query: { tab: 'devices' } })"
          @select-knowledge-base="returnToFiles(selectKnowledgeBase, $event)"
          @reload-knowledge-bases="loadKnowledgeBases"
          @select-path="returnToFiles(selectWorkspacePath, $event)"
        />
      </template>
      <WorkspaceDevices
        v-if="devicesVisited" v-show="devicesActive" :active="devicesActive"
      />
      <div v-if="filesVisited" v-show="!devicesActive" class="workspace-files">
        <a-alert
          v-if="uploadError && !isKnowledgeSource" class="upload-error" type="error"
          :message="uploadError" show-icon closable @close="uploadError = ''"
        />
        <WorkspaceOverview
          v-if="activeSourceKey === 'overview'" v-show="!previewFile" ref="overviewRef"
          @open-file="loadWorkspacePreview" @open-artifact="loadArtifactPreview" @open-directory="selectWorkspacePath"
        >
          <template #actions>
            <WorkspaceActions :uploading="uploadingFile" writable v-on="toolbarEvents" />
          </template>
        </WorkspaceOverview>
        <WorkspaceFileList
          v-else v-show="!previewFile"
          :entries="entries"
          :current-path="currentPath"
          :selected-path="selectedEntry?.path || ''"
          :selected-paths="selectedPaths"
          :deleting-paths="deletingPaths"
          :selection-mode="selectionMode"
          :loading="loadingTree"
          :readonly="isKnowledgeSource"
          :root-label="selectedKnowledgeBase?.name || '全部文件'"
          :breadcrumb-items="isKnowledgeSource ? knowledgeBreadcrumbItems : null"
          :pagination="isKnowledgeSource ? knowledgePagination : null"
          :uploadable="personalUploadEnabled"
          @select-entry="handleSelectEntry"
          @breadcrumb-click="handleListBreadcrumbClick"
          @update:selected-paths="selectedPaths = $event"
          @update:selection-mode="handleSelectionModeChange"
          @delete-selected="confirmDeleteEntries(selectedEntries)"
          @delete-entry="(entry) => confirmDeleteEntries([entry])"
          @download-entry="downloadEntry"
          @page-change="handleKnowledgePageChange"
          @upload-drop="handleDropUpload"
        >
          <template #actions>
            <a-button v-if="isAgentsWorkspacePath" class="workspace-toolbar-icon lucide-icon-btn" title="Agents 目录说明" aria-label="Agents 目录说明" @click="agentsGuideModalVisible = true">
              <CircleHelp :size="16" />
            </a-button>
            <WorkspaceActions :uploading="uploadingFile" :writable="personalUploadEnabled" v-on="toolbarEvents" />
          </template>
        </WorkspaceFileList>
        <WorkspacePreviewPane
          v-if="previewFile" ref="previewPane" :file="displayedPreviewFile" :file-path="selectedPreviewPath"
          :active="inWorkspace && !devicesActive"
          :editable="previewEditable" :saving="savingPreviewFile"
          @close="returnToFiles(returnFromPreview)" @download="downloadEntry(selectedEntry)" @save="handleSavePreviewFile"
        />
      </div>
    </SidebarPageLayout>

    <a-modal
      v-model:open="createDirectoryModalVisible"
      title="新建文件夹"
      okText="创建"
      cancelText="取消"
      :confirm-loading="creatingDirectory"
      @ok="createDirectory"
    >
      <a-input
        v-model:value="newDirectoryName"
        placeholder="请输入文件夹名称"
        :disabled="creatingDirectory"
        @keyup.enter="createDirectory"
      />
    </a-modal>

    <a-modal
      v-model:open="agentsGuideModalVisible"
      title="Agents 目录说明"
      okText="我知道了"
      :cancelButtonProps="{ style: { display: 'none' } }"
      @ok="agentsGuideModalVisible = false"
    >
      <div class="agents-guide-content">
        <p>
          这个文件夹中的说明文件会在合适的时机注入到 Agent
          的执行流程中，用来补充你的长期偏好、业务背景和协作要求。
        </p>
        <p>
          目前支持 <code>AGENTS.md</code>、<code>USER.md</code> 和
          <code>MEMORY.md</code>：其中内容会在每次会话中注入到 Agent
          Prompt，分别适合写入行为约束、用户信息和希望 Agent 记住的信息。
        </p>

        <section class="agents-guide-section">
          <h3>填写建议</h3>
          <ul>
            <li>写清常用工作背景，例如部门职责、常见任务、知识库使用方式。</li>
            <li>写清回答偏好，例如语言风格、详略程度、是否优先给结论。</li>
            <li>写清业务术语和固定称呼，帮助 Agent 保持表达一致。</li>
            <li>写清资料使用要求，例如优先引用哪些知识库、哪些内容需要谨慎确认。</li>
            <li>写清协作边界，例如不确定时先提问，涉及重要决策时先给方案再执行。</li>
            <li>优先使用明确、可执行的规则，避免“尽量做好”这类模糊描述。</li>
          </ul>
        </section>
      </div>
    </a-modal>

  </div>
</template>

<script setup>
import { computed, nextTick, onActivated, onBeforeUnmount, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { message, Modal } from 'ant-design-vue'
import { CircleHelp } from '@lucide/vue'
import SidebarPageLayout from '@/shared/ui/SidebarPageLayout.vue'
import WorkspaceActions from '@/modules/workspace/ui/WorkspaceActions.vue'
import WorkspaceOverview from '@/modules/workspace/ui/WorkspaceOverview.vue'
import WorkspaceFileList from '@/modules/workspace/ui/WorkspaceFileList.vue'
import WorkspaceSidebar from '@/modules/workspace/ui/WorkspaceSidebar.vue'
import {
  WORKSPACE_UPLOAD_MAX_FILES,
  buildFolderUploadBatches,
  collectFolderUploadEntries,
  traverseDirectoryEntry,
  validateFolderUploadEntries
} from '@/modules/workspace'
import { threadApi } from '@/apis/agent_api'
import { knowledgeBaseApi } from '@/apis/knowledge_api'
import { useUserStore } from '@/modules/identity'
import {
  createWorkspaceDirectory,
  deleteWorkspacePath,
  downloadWorkspaceFile,
  downloadWorkspaceKnowledgeFile,
  getWorkspaceFileContent,
  openWorkspaceFile,
  getWorkspaceKnowledgeFileContent,
  getWorkspaceKnowledgeTree,
  getWorkspaceTree,
  saveWorkspaceFileContent,
  searchWorkspaceFiles,
  uploadWorkspaceFiles
} from '@/apis/workspace_api'
import GlobalSearchModal from '@/modules/session/ui/GlobalSearchModal.vue'
import { normalizePreviewResponse } from '@/shared/lib/file_preview'
import { downloadResponse } from '@/shared/lib/file_utils'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'

const WorkspaceDevices = createAsyncPanel(() => import('@/modules/workspace/ui/WorkspaceDevices.vue'))
const WorkspacePreviewPane = createAsyncPanel(() => import('@/modules/workspace/ui/WorkspacePreviewPane.vue'))

const userStore = useUserStore()
const route = useRoute()
const router = useRouter()

const inWorkspace = computed(() => route.name === 'WorkspaceComp')
const devicesActive = computed(
  () => inWorkspace.value && route.query.tab === 'devices' && !route.query.open
)
const devicesVisited = ref(devicesActive.value)
const filesVisited = ref(!devicesActive.value)

// 按需加载两个面板，设备页保留自己的环境变量编辑。
watch([inWorkspace, devicesActive], ([current, active]) => {
  if (!current) return
  if (active) devicesVisited.value = true
  else filesVisited.value = true
})

const previewPane = ref(null)
/** 侧栏切换、搜索和关闭预览共用离开确认。退出登录走独立的强制清理。 */
const returnToFiles = async (select, ...args) => {
  const session = userStore.sessionRevision
  if (previewPane.value && !(await previewPane.value.confirmLeave())) return
  if (session !== userStore.sessionRevision) return
  if (devicesActive.value) {
    const query = { ...route.query }
    delete query.tab
    await router.push({ path: route.path, query })
    if (devicesActive.value || session !== userStore.sessionRevision) return
  }
  await select(...args)
}

const activeSourceKey = ref('overview')
const overviewRef = ref(null)
const currentPath = ref('/')
const fileSearchOpen = ref(false)

// 搜索命中后切到文件所在目录并打开预览
const handleFileSearchSelect = async (entry) => {
  if (!entry?.path) return
  if (activeSourceKey.value === 'overview') {
    await loadWorkspacePreview(entry)
  } else {
    await openFileByPath(entry.path)
  }
}

// 侧边栏全局搜索选中工作区文件后，通过 query 跳转打开对应文件
const openFileByPath = async (path) => {
  if (!path) return
  const parentPath = String(path).replace(/\/[^/]+$/, '') || '/'
  const session = userStore.sessionRevision
  const directoryEntries = await selectWorkspacePath(parentPath)
  if (!directoryEntries || session !== userStore.sessionRevision) return
  const matched = directoryEntries.find((item) => item.path === String(path))
  if (!matched) return
  await loadWorkspacePreview(matched)
  // 消费本次打开请求，同一路径在预览收起后也可以再次打开。
  if (session === userStore.sessionRevision && inWorkspace.value && route.query.open === path) {
    const query = { ...route.query }
    delete query.open
    if (query.tab === 'devices') delete query.tab
    await router.replace({ query })
  }
}
const knowledgeBreadcrumbItems = ref([])
const entries = ref([])
const selectedEntry = ref(null)
const selectedPaths = ref([])
const selectionMode = ref(false)
const previewFile = ref(null)
const previewObjectUrl = ref('')
const loadingTree = ref(false)
const savingPreviewFile = ref(false)
const knowledgeListStatus = ref('loading')
const knowledgeBases = ref([])
const selectedKnowledgeBase = ref(null)
const createDirectoryModalVisible = ref(false)
const agentsGuideModalVisible = ref(false)
const newDirectoryName = ref('')
const creatingDirectory = ref(false)
const uploadingFile = ref(false)
const uploadError = ref('')
const uploadInputRef = ref(null)
const folderUploadInputRef = ref(null)
const deletingPaths = ref([])
const previewRequestId = ref(0)
const AGENTS_WORKSPACE_PATH = '/agents'
const knowledgeFileBrowser = reactive({
  page: 1,
  pageSize: 100,
  total: 0
})

const isKnowledgeSource = computed(() => activeSourceKey.value.startsWith('knowledge-base:'))
const comparablePath = (path) => String(path || '/').replace(/\/$/, '') || '/'
const isSameOrChildPath = (path, targetPath) => {
  const normalizedPath = comparablePath(path)
  const normalizedTargetPath = comparablePath(targetPath)
  return (
    normalizedPath === normalizedTargetPath || normalizedPath.startsWith(`${normalizedTargetPath}/`)
  )
}
const isAgentsWorkspacePath = computed(
  () =>
    activeSourceKey.value === 'personal' &&
    comparablePath(currentPath.value) === AGENTS_WORKSPACE_PATH
)
const personalUploadEnabled = computed(() => activeSourceKey.value === 'personal')
const displayedPreviewFile = computed(() => {
  const file = previewFile.value
  if (!file?.revision || file.truncated || typeof file.content !== 'string') return file
  return { ...file, content: file.content.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n') }
})
const previewEditable = computed(() => {
  const file = displayedPreviewFile.value
  return (
    !isKnowledgeSource.value &&
    selectedEntry.value?.source !== 'artifact' &&
    !selectedEntry.value?.readonly &&
    file?.status === 'ready' &&
    !file.truncated &&
    Boolean(file.revision)
  )
})
const uploadTarget = computed(() => activeSourceKey.value === 'overview' ? '/' : currentPath.value)
const selectedPreviewPath = computed(() =>
  selectedEntry.value?.source === 'knowledge' || selectedEntry.value?.source === 'artifact'
    ? selectedEntry.value.name || ''
    : selectedEntry.value?.path || ''
)
const knowledgePagination = computed(() => ({
  current: knowledgeFileBrowser.page,
  pageSize: knowledgeFileBrowser.pageSize,
  total: knowledgeFileBrowser.total,
  showSizeChanger: true,
  pageSizeOptions: ['100', '300', '500']
}))

const selectedEntries = computed(() => {
  const selectedPathSet = new Set(selectedPaths.value)
  return entries.value.filter((entry) => selectedPathSet.has(entry.path))
})

let previewTrigger = null

const loadWorkspacePreview = (entry) => loadPreview(entry, () => openWorkspaceFile(entry.path))

const loadKnowledgePreview = (entry) => loadPreview(entry, () => getWorkspaceKnowledgeFileContent(entry.kb_id, entry.file_id))

const loadArtifactPreview = (entry) => loadPreview({
  ...entry,
  source: 'artifact',
  resourceBaseUrl: threadApi.getThreadArtifactUrl(entry.thread_id, entry.path)
}, () => threadApi.previewThreadArtifact(entry.thread_id, entry.path))

/** 按来源读取预览，快速切换时只发布当前请求的内容。 */
const loadPreview = async (entry, fetchResponse, pendingRequestId) => {
  const requestId = pendingRequestId ?? startPreviewRequest(entry)
  try {
    const response = await fetchResponse()
    if (!isCurrentPreviewEntry(requestId, entry)) return
    const file = await normalizePreviewResponse(response, entry)
    applyPreviewFile(requestId, entry, file)
  } catch (error) {
    if (!isCurrentPreviewEntry(requestId, entry)) return
    console.warn('加载文件预览失败:', error)
    previewFile.value = buildPreviewErrorFile(entry, error)
    message.error(error?.message || '加载文件预览失败')
  }
}

const startPreviewRequest = (entry) => {
  if (!previewFile.value) previewTrigger = document.activeElement
  const requestId = previewRequestId.value + 1
  previewRequestId.value = requestId
  selectedEntry.value = entry
  revokePreviewObjectUrl()
  previewFile.value = buildPreviewLoadingFile(entry)
  return requestId
}

const applyPreviewFile = (requestId, entry, file) => {
  if (!isCurrentPreviewEntry(requestId, entry)) {
    if (file.previewUrl) {
      window.URL.revokeObjectURL(file.previewUrl)
    }
    return
  }

  if (file.previewUrl) {
    revokePreviewObjectUrl()
    previewObjectUrl.value = file.previewUrl
  }
  previewFile.value = file
}

const isCurrentPreviewEntry = (requestId, entry) => {
  if (previewRequestId.value !== requestId) return false
  if (entry.source === 'knowledge') {
    return selectedEntry.value?.file_id === entry.file_id
  }
  return selectedEntry.value?.path === entry.path
}

const buildPreviewLoadingFile = (entry) => ({
  ...entry,
  content: '',
  status: 'loading',
  supported: true,
  previewType: 'text',
  message: '',
  previewUrl: ''
})

const buildPreviewErrorFile = (entry, error) => ({
  ...entry,
  content: '',
  status: 'error',
  errorMessage: error?.message || '文件预览失败',
  supported: false,
  previewType: 'unsupported',
  message: error?.message || '文件预览失败',
  previewUrl: ''
})

const revokePreviewObjectUrl = () => {
  if (!previewObjectUrl.value) return
  window.URL.revokeObjectURL(previewObjectUrl.value)
  previewObjectUrl.value = ''
}

const syncSelectedPaths = () => {
  const entryPathSet = new Set(entries.value.map((entry) => entry.path))
  selectedPaths.value = selectedPaths.value.filter((path) => entryPathSet.has(path))
}

const clearWorkspaceSelection = () => {
  selectedPaths.value = []
}

const handleSelectionModeChange = (enabled) => {
  selectionMode.value = enabled
  if (!enabled) {
    clearWorkspaceSelection()
  }
}

let directoryRequestId = 0
/** 只返回本次成功载入的目录，过期的搜索请求不能借用新会话的同名文件。 */
const loadWorkspaceEntries = async (path = '/') => {
  const requestId = ++directoryRequestId
  currentPath.value = path
  loadingTree.value = true
  try {
    const response = await getWorkspaceTree(path)
    if (requestId !== directoryRequestId) return
    entries.value = response.entries || []
    knowledgeBreadcrumbItems.value = []
    syncSelectedPaths()
    if (!selectedPaths.value.length) {
      selectionMode.value = false
    }
    return entries.value
  } catch (error) {
    if (requestId !== directoryRequestId) return
    entries.value = []
    console.warn('加载个人空间目录失败:', error)
    message.error('加载个人空间目录失败')
  } finally {
    if (requestId === directoryRequestId) loadingTree.value = false
  }
}

const loadKnowledgeEntries = async (
  knowledgeBase,
  { parentId = null, page = 1, pageSize = knowledgeFileBrowser.pageSize, breadcrumbs = null } = {}
) => {
  if (!knowledgeBase?.kb_id) return

  const requestId = ++directoryRequestId
  loadingTree.value = true
  try {
    const response = await getWorkspaceKnowledgeTree(knowledgeBase.kb_id, {
      parentId,
      page,
      pageSize
    })
    if (requestId !== directoryRequestId) return
    entries.value = response.entries || []
    knowledgeBreadcrumbItems.value = breadcrumbs || [
      {
        name: knowledgeBase.name || '知识库',
        path: '/',
        parentId: null
      }
    ]
    currentPath.value = knowledgeBreadcrumbItems.value.at(-1)?.path || '/'
    Object.assign(knowledgeFileBrowser, {
      page: response.page || page,
      pageSize: response.page_size || pageSize,
      total: response.total || 0
    })
    syncSelectedPaths()
    if (!selectedPaths.value.length) {
      selectionMode.value = false
    }
  } catch (error) {
    if (requestId !== directoryRequestId) return
    console.warn('加载知识库目录失败:', error)
    entries.value = []
    message.error(error?.message || '加载知识库目录失败')
  } finally {
    if (requestId === directoryRequestId) loadingTree.value = false
  }
}

let knowledgeListRequestId = 0
/** 首次进入和权限变更可与导航共用请求。返回缓存页面或手动刷新时重新核对。 */
const loadKnowledgeBases = async ({ share = false } = {}) => {
  const requestId = ++knowledgeListRequestId
  knowledgeListStatus.value = 'loading'
  try {
    const response = await knowledgeBaseApi.getAccessibleKnowledgeBases(share ? userStore.accessIdentity : undefined)
    if (requestId !== knowledgeListRequestId) return
    knowledgeBases.value = response.knowledge_bases.filter(kb => kb.supports_documents !== false)
    knowledgeListStatus.value = 'ready'
  } catch (error) {
    if (requestId !== knowledgeListRequestId) return
    knowledgeBases.value = []
    // Knowledge 关闭时，服务端不会挂载可访问知识库集合路由。
    knowledgeListStatus.value = error?.status === 404 ? 'unavailable' : 'error'
    if (knowledgeListStatus.value === 'error') return
  }
  if (selectedKnowledgeBase.value && !knowledgeBases.value.some(kb => kb.kb_id === selectedKnowledgeBase.value.kb_id)) {
    selectOverview()
  }
}

/** 回到概览或离开知识库时清空目录，旧请求不能再填回文件。 */
const clearDirectory = () => {
  ++directoryRequestId
  loadingTree.value = false
  selectedKnowledgeBase.value = null
  entries.value = []
  currentPath.value = '/'
  knowledgeBreadcrumbItems.value = []
  Object.assign(knowledgeFileBrowser, { page: 1, total: 0 })
  selectionMode.value = false
  clearWorkspaceSelection()
}

const selectOverview = () => {
  closePreview()
  clearDirectory()
  activeSourceKey.value = 'overview'
  overviewRef.value?.refresh()
}

const selectWorkspacePath = (path) => {
  if (selectedKnowledgeBase.value) clearDirectory()
  activeSourceKey.value = 'personal'
  closePreview()
  clearWorkspaceSelection()
  return loadWorkspaceEntries(path)
}

const selectKnowledgeBreadcrumb = async (item, index) => {
  if (!selectedKnowledgeBase.value || !item) return
  closePreview()
  clearWorkspaceSelection()
  const breadcrumbs = knowledgeBreadcrumbItems.value.slice(0, index + 1)
  await loadKnowledgeEntries(selectedKnowledgeBase.value, {
    parentId: item.parentId || null,
    page: 1,
    breadcrumbs
  })
}

const handleListBreadcrumbClick = async ({ item, index }) => {
  if (isKnowledgeSource.value) {
    await selectKnowledgeBreadcrumb(item, index)
    return
  }
  await selectWorkspacePath(item?.path || '/')
}

const selectKnowledgeBase = async (target) => {
  // 从设备页返回需要等待导航，期间权限可能已变。
  const knowledgeBase = knowledgeBases.value.find(kb => kb.kb_id === target?.kb_id)
  if (!knowledgeBase) return
  closePreview()
  clearWorkspaceSelection()
  selectedKnowledgeBase.value = knowledgeBase
  activeSourceKey.value = `knowledge-base:${knowledgeBase.kb_id}`
  await loadKnowledgeEntries(knowledgeBase)
}

const openKnowledgeDirectory = async (entry) => {
  closePreview()
  clearWorkspaceSelection()
  const parentPath = knowledgeBreadcrumbItems.value.at(-1)?.path || '/'
  const nextPath = parentPath === '/' ? `/${entry.name}` : `${parentPath}/${entry.name}`
  const nextBreadcrumb = {
    name: entry.name,
    path: nextPath,
    parentId: entry.file_id
  }
  await loadKnowledgeEntries(selectedKnowledgeBase.value, {
    parentId: nextBreadcrumb.parentId,
    page: 1,
    breadcrumbs: [...knowledgeBreadcrumbItems.value, nextBreadcrumb]
  })
}

const handleKnowledgePageChange = async ({ page, pageSize }) => {
  if (!selectedKnowledgeBase.value || !isKnowledgeSource.value) return
  closePreview()
  clearWorkspaceSelection()
  const currentBreadcrumb = knowledgeBreadcrumbItems.value.at(-1)
  await loadKnowledgeEntries(selectedKnowledgeBase.value, {
    parentId: currentBreadcrumb?.parentId || null,
    page,
    pageSize,
    breadcrumbs: [...knowledgeBreadcrumbItems.value]
  })
}

const handleSelectEntry = (entry) => {
  if (entry.is_dir) {
    return isKnowledgeSource.value ? openKnowledgeDirectory(entry) : selectWorkspacePath(entry.path)
  }
  return isKnowledgeSource.value ? loadKnowledgePreview(entry) : loadWorkspacePreview(entry)
}

const closePreview = () => {
  previewRequestId.value += 1
  selectedEntry.value = null
  previewFile.value = null
  revokePreviewObjectUrl()
}

const returnFromPreview = async () => {
  closePreview()
  if (activeSourceKey.value === 'overview') await overviewRef.value?.refresh()
  await nextTick()
  if (!previewFile.value && previewTrigger?.isConnected) previewTrigger.focus()
  previewTrigger = null
}

/** 每种写入只允许一次在途操作。登录变化或组件卸载后，旧回执不能更新界面。 */
const beginFileOperation = (pending) => {
  const session = userStore.sessionRevision
  pending.value = true
  return () => pending.value && session === userStore.sessionRevision
}

const handleSavePreviewFile = async (draft) => {
  if (!previewEditable.value) {
    message.warning('当前文件为只读，无法保存')
    return
  }
  if (!selectedEntry.value?.path || savingPreviewFile.value) return

  const isCurrent = beginFileOperation(savingPreviewFile)
  const entry = selectedEntry.value
  const requestId = previewRequestId.value
  try {
    // 编辑框统一使用 LF，保存时还原原件的 UTF-8 签名和行尾。
    const original = previewFile.value.content
    const bom = original.startsWith('\uFEFF') ? '\uFEFF' : ''
    const newline = original.match(/\r\n?|\n/)?.[0] ?? '\n'
    const content = bom + draft.replace(/\r\n?|\n/g, newline)
    const response = await saveWorkspaceFileContent(entry.path, content, previewFile.value.revision)
    if (!isCurrent() || !isCurrentPreviewEntry(requestId, entry)) return
    if (response.entry) selectedEntry.value = response.entry
    previewFile.value = {
      ...previewFile.value,
      content,
      revision: response.revision,
      editLimitReached: response.revision === null
    }
    if (activeSourceKey.value === 'personal') await loadWorkspaceEntries(currentPath.value)
    if (isCurrent()) message.success('文件保存成功')
  } catch (error) {
    if (!isCurrent() || !isCurrentPreviewEntry(requestId, entry)) return
    console.warn('保存个人空间文件失败:', error)
    message.error(error?.message || '文件保存失败')
  } finally {
    if (isCurrent()) savingPreviewFile.value = false
  }
}

const openCreateDirectoryModal = () => {
  if (isKnowledgeSource.value) return
  newDirectoryName.value = ''
  createDirectoryModalVisible.value = true
}

/** 知识库与个人空间可能有同名路径，写入回执只更新原来的个人目录。 */
const isCurrentPersonalDirectory = (path) =>
  activeSourceKey.value === 'personal' && currentPath.value === path

const refreshIfCurrentDirectory = async (path) => {
  if (isCurrentPersonalDirectory(path)) await loadWorkspaceEntries(path)
}

const createDirectory = async () => {
  if (creatingDirectory.value) return
  const directoryName = newDirectoryName.value.trim()
  if (!directoryName) {
    message.warning('请输入文件夹名')
    return
  }

  const isCurrent = beginFileOperation(creatingDirectory)
  try {
    const target = uploadTarget.value
    await createWorkspaceDirectory(target, directoryName)
    if (!isCurrent()) return
    await refreshIfCurrentDirectory(target)
    if (!isCurrent()) return
    createDirectoryModalVisible.value = false
    newDirectoryName.value = ''
    message.success('文件夹创建成功')
  } catch (error) {
    if (!isCurrent()) return
    console.warn('创建文件夹失败:', error)
    message.error(error?.message || '创建文件夹失败')
  } finally {
    if (isCurrent()) creatingDirectory.value = false
  }
}

const openUploadPicker = (input) => {
  if (isKnowledgeSource.value || uploadingFile.value || !input) return
  input.value = ''
  input.click()
}

/** 每批上传都会读取当前凭据，更换登录会话后不能再发送下一批。 */
const beginUpload = () => {
  uploadError.value = ''
  return beginFileOperation(uploadingFile)
}

// 静态确认框独立于页面挂载，登录会话结束时也要关闭，避免旧确认删除新账号的同名文件。
let deleteDialog
const invalidateFileOperations = () => {
  creatingDirectory.value = false
  savingPreviewFile.value = false
  uploadingFile.value = false
  uploadError.value = ''
  deletingPaths.value = []
  deleteDialog?.destroy()
  deleteDialog = null
}
onBeforeUnmount(invalidateFileOperations)

const handleUploadInputChange = async (event) => {
  const files = Array.from(event.target?.files || [])
  if (!files.length || uploadingFile.value) return
  if (files.length > WORKSPACE_UPLOAD_MAX_FILES) {
    message.warning(`一次最多上传 ${WORKSPACE_UPLOAD_MAX_FILES} 个文件`)
    event.target.value = ''
    return
  }

  const isCurrent = beginUpload()
  try {
    const target = uploadTarget.value
    await uploadWorkspaceFiles(target, files)
    if (!isCurrent()) return
    await refreshIfCurrentDirectory(target)
    if (!isCurrent()) return
    message.success(`${files.length} 个文件上传成功`)
  } catch (error) {
    if (!isCurrent()) return
    console.warn('上传文件失败:', error)
    const hint = error?.status === 400 ? ' 请检查是否存在同名文件，重命名后再上传。' : ''
    uploadError.value = `${files.map((file) => file.name).join('、')} 上传失败：${error?.message || '请重试'}。${hint}`
    message.error(uploadError.value)
  } finally {
    if (isCurrent()) {
      uploadingFile.value = false
      event.target.value = ''
    }
  }
}

const uploadFolderBatch = (parentPath, batch) =>
  uploadWorkspaceFiles(
    parentPath,
    batch.map((entry) => entry.file),
    batch.map((entry) => entry.relativePath)
  )

const formatFolderUploadFailure = (failed, batchCount, uploadedCount) => {
  const names = failed.batch
    .slice(0, 3)
    .map((entry) => entry.relativePath)
    .join('、')
  const remainder = failed.batch.length > 3 ? ` 等 ${failed.batch.length} 个文件` : ''
  const hint =
    failed.error?.status === 413
      ? ' 文件过大，请压缩或拆分后重试。'
      : failed.error?.status === 400
        ? ' 请检查目标路径是否已存在同名文件或目录；已成功批次不会回滚，重试前请删除已上传文件后重选整个根文件夹。'
        : ''
  return `已上传 ${uploadedCount} 个文件；第 ${failed.index + 1}/${batchCount} 批失败：${names}${remainder}。${failed.error?.message || '请重试'}${hint}`
}

const handleDropUpload = async (roots) => {
  if (!personalUploadEnabled.value || uploadingFile.value) return
  const plainFiles = roots?.files || []
  const directories = roots?.directories || []
  if (!plainFiles.length && !directories.length) return
  if (plainFiles.length > WORKSPACE_UPLOAD_MAX_FILES) {
    message.warning(`一次最多上传 ${WORKSPACE_UPLOAD_MAX_FILES} 个文件`)
    return
  }

  const parentPath = uploadTarget.value
  const isCurrent = beginUpload()
  let uploadedCount = 0
  try {
    if (plainFiles.length) {
      await uploadWorkspaceFiles(parentPath, plainFiles)
      if (!isCurrent()) return
      uploadedCount += plainFiles.length
    }
    for (const directory of directories) {
      const entries = await traverseDirectoryEntry(directory.entry)
      if (!isCurrent()) return
      if (!entries.length) continue
      validateFolderUploadEntries(entries)
      for (const batch of buildFolderUploadBatches(entries)) {
        await uploadFolderBatch(parentPath, batch)
        if (!isCurrent()) return
        uploadedCount += batch.length
      }
    }
    if (uploadedCount) {
      message.success(`${uploadedCount} 个文件上传成功`)
    } else {
      message.info('拖拽内容里没有可上传的文件；空文件夹不会被上传')
    }
  } catch (error) {
    if (!isCurrent()) return
    console.warn('拖拽上传失败:', error)
    const subject = plainFiles.length && !uploadedCount ? plainFiles.map((file) => file.name).join('、') : '拖拽内容'
    const hint =
      error?.status === 413
        ? ' 文件过大，请压缩或拆分后重试。'
        : error?.status === 400
          ? ' 请检查目标路径是否已存在同名文件或目录；已成功部分不会回滚。'
          : ''
    uploadError.value = `${subject} 上传失败：${error?.message || '请重试'}。${hint}`
    message.error(uploadError.value)
  } finally {
    if (isCurrent()) {
      uploadingFile.value = false
      // 部分成功也要回读最终状态，不能依赖成功分支。
      await refreshIfCurrentDirectory(parentPath)
    }
  }
}

const handleFolderUploadInputChange = async (event) => {
  const input = event.target
  const files = Array.from(input?.files || [])
  if (uploadingFile.value) {
    input.value = ''
    return
  }
  if (!files.length) {
    input.value = ''
    message.info('文件夹中没有可上传的文件；空文件夹不会被上传')
    return
  }

  let batches
  try {
    const entries = collectFolderUploadEntries(files)
    validateFolderUploadEntries(entries)
    batches = buildFolderUploadBatches(entries)
  } catch (error) {
    uploadError.value = error?.message || '文件夹内容无效'
    message.error(uploadError.value)
    input.value = ''
    return
  }

  const parentPath = uploadTarget.value
  const isCurrent = beginUpload()
  let uploadedCount = 0
  let failed = null
  try {
    for (const [index, batch] of batches.entries()) {
      if (!isCurrent()) return
      try {
        await uploadFolderBatch(parentPath, batch)
        uploadedCount += batch.length
      } catch (error) {
        failed = { index, batch, error }
        break
      }
    }
    if (!isCurrent()) return
    await refreshIfCurrentDirectory(parentPath)
    if (!isCurrent()) return
    if (failed) {
      uploadError.value = formatFolderUploadFailure(failed, batches.length, uploadedCount)
      message.error(uploadError.value)
    } else {
      message.success(`${uploadedCount} 个文件上传成功`)
    }
  } finally {
    if (isCurrent()) {
      uploadingFile.value = false
      input.value = ''
    }
  }
}

const confirmDeleteEntries = (targetEntries) => {
  const validEntries = (targetEntries || []).filter(Boolean)
  if (!validEntries.length || deleteDialog) return

  const isBatch = validEntries.length > 1
  const firstEntry = validEntries[0]
  const dialog = Modal.confirm({
    title: isBatch
      ? `确认删除选中的 ${validEntries.length} 项？`
      : firstEntry.is_dir
        ? `确认删除文件夹「${firstEntry.name}」？`
        : `确认删除文件「${firstEntry.name}」？`,
    content:
      isBatch || firstEntry.is_dir
        ? '将删除文件夹及其所有内容，删除后不可恢复。'
        : '删除后不可恢复。',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    afterClose() {
      if (deleteDialog === dialog) deleteDialog = null
    },
    onOk() {
      if (deleteDialog === dialog) return deleteEntries(validEntries)
    }
  })
  deleteDialog = dialog
}

/** 删除期间可以继续浏览。原目录需要刷新，已删目录中的用户需要回到父目录。 */
const refreshAfterDeletion = async (directory, paths) => {
  if (activeSourceKey.value !== 'personal') return
  const wasDeleted = (path) => paths.some(target => isSameOrChildPath(path, target))
  if (wasDeleted(currentPath.value)) return selectWorkspacePath(directory)
  if (currentPath.value !== directory) return

  if (selectedEntry.value && wasDeleted(selectedEntry.value.path)) closePreview()
  clearWorkspaceSelection()
  await loadWorkspaceEntries(directory)
}

const deleteEntries = async (targetEntries) => {
  // 确认框可能先于请求关闭。用本批路径区分已发出的删除请求与新会话。
  deletingPaths.value = targetEntries.map((entry) => entry.path)
  const paths = deletingPaths.value
  const directory = currentPath.value
  try {
    await Promise.all(paths.map((path) => deleteWorkspacePath(path)))
    if (deletingPaths.value !== paths) return
    await refreshAfterDeletion(directory, paths)
    if (deletingPaths.value !== paths) return
    message.success(paths.length > 1 ? '选中项删除成功' : '删除成功')
  } catch (error) {
    if (deletingPaths.value !== paths) return
    console.warn('删除个人空间文件失败:', error)
    message.error(error?.message || '删除失败')
    await refreshIfCurrentDirectory(directory)
  } finally {
    if (deletingPaths.value === paths) deletingPaths.value = []
  }
}

const downloadEntry = async (entry) => {
  if (!entry || entry.is_dir) return

  try {
    const response =
      entry.source === 'knowledge'
        ? await downloadWorkspaceKnowledgeFile(entry.kb_id, entry.file_id)
        : entry.source === 'artifact'
          ? await threadApi.downloadThreadArtifact(entry.thread_id, entry.path)
          : await downloadWorkspaceFile(entry.path)
    await downloadResponse(response, entry.name || 'download')
  } catch (error) {
    console.warn('下载文件失败:', error)
    message.error(error?.message || '下载文件失败')
  }
}

const toolbarEvents = {
  search: () => { fileSearchOpen.value = true },
  'upload-file': () => openUploadPicker(uploadInputRef.value),
  'upload-folder': () => openUploadPicker(folderUploadInputRef.value),
  'create-directory': openCreateDirectoryModal
}

let workspaceMounted = false
onMounted(() => {
  loadKnowledgeBases({ share: true })
  nextTick(() => { workspaceMounted = true })
})

onActivated(async () => {
  if (!workspaceMounted) return
  void loadKnowledgeBases()
  // 路由携带打开请求时，目录加载和预览由下方的 watcher 独占。
  if (route.query.open || devicesActive.value) return
  const entry = selectedEntry.value
  if (activeSourceKey.value === 'overview') {
    if (!entry) await overviewRef.value?.refresh()
    else if (entry.source === 'artifact') await loadArtifactPreview(entry)
    else await loadPreview(entry, () => getWorkspaceFileContent(entry.path))
    return
  }
  if (activeSourceKey.value !== 'personal') return
  if (!entry) return loadWorkspaceEntries(currentPath.value)
  // 目录和原件共用一次预览请求，等待目录时不能编辑上次的内容。
  const requestId = startPreviewRequest(entry)
  const files = await loadWorkspaceEntries(currentPath.value)
  if (!isCurrentPreviewEntry(requestId, entry)) return
  if (files?.some(item => item.path === entry.path)) {
    await loadPreview(entry, () => getWorkspaceFileContent(entry.path), requestId)
  } else {
    closePreview()
  }
})

watch(() => inWorkspace.value && route.query.open, (path) => {
  if (path) openFileByPath(path)
}, { immediate: true })

// 重新登录时销毁子视图中的草稿，清空页面持有的目录、请求和弹窗。
watch(() => userStore.sessionRevision, () => {
  invalidateFileOperations()
  closePreview()
  clearDirectory()
  activeSourceKey.value = 'overview'
  fileSearchOpen.value = false
  createDirectoryModalVisible.value = false
  newDirectoryName.value = ''
}, { flush: 'sync' })

// 账户刷新可能连续更新角色和部门。先清除旧库内容，合并本轮授权读取，保留个人文件草稿。
watch(() => userStore.accessIdentity, async () => {
  const requestId = ++knowledgeListRequestId
  knowledgeBases.value = []
  knowledgeListStatus.value = 'loading'
  if (selectedKnowledgeBase.value) selectOverview()
  await nextTick()
  if (requestId === knowledgeListRequestId && inWorkspace.value && userStore.isLoggedIn) {
    await loadKnowledgeBases({ share: true })
  }
}, { flush: 'sync' })

onUnmounted(closePreview)
</script>

<style scoped lang="less">
.upload-error {
  margin: 12px;
  overflow-wrap: anywhere;
}

.workspace-view {
  --workspace-content-inset: var(--page-padding);
  --workspace-action-size: 32px;
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}

.upload-input {
  display: none;
}

.workspace-files { display: contents; }

.workspace-files > :deep(.workspace-list-shell),
.workspace-files > :deep(.workspace-overview),
.workspace-files > :deep(.workspace-preview-pane) { flex: 1; min-height: 0; }

.workspace-view :deep(.workspace-overview .page-header),
.workspace-view :deep(.workspace-file-list .file-browser-header) {
  min-height: calc(var(--sidebar-page-heading-height) + 1px);
  padding: 6px var(--workspace-content-inset);
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 16px;
}

.workspace-view :deep(.workspace-overview .page-header-left) { width: auto; }
.workspace-view :deep(.workspace-file-list .file-browser-breadcrumb-label) {
  color: var(--gray-600);
}
.workspace-view :deep(.workspace-file-list .file-browser-breadcrumb-item.active .file-browser-breadcrumb-label) {
  color: var(--gray-2000);
  font-size: 16px;
  font-weight: 600;
}

.workspace-view :deep(.workspace-overview .page-header-right),
.workspace-view :deep(.workspace-file-list .file-browser-actions) {
  width: auto;
  max-width: 100%;
  margin-left: auto;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}

.workspace-view :deep(.workspace-overview .page-header-right .ant-btn),
.workspace-view :deep(.workspace-file-list .file-browser-actions .ant-btn) {
  height: var(--workspace-action-size);
}

.workspace-view :deep(.workspace-toolbar-icon) {
  width: var(--workspace-action-size);
  padding: 0;
}

.agents-guide-content {
  color: var(--gray-700);
  font-size: 14px;
  line-height: 1.7;

  p {
    margin: 0 0 12px;
  }

  code {
    padding: 2px 5px;
    border-radius: 4px;
    background: var(--gray-50);
    color: var(--main-700);
    font-size: 13px;
  }
}

.agents-guide-section {
  margin-top: 16px;
  padding: 14px 16px;
  border: 1px solid var(--gray-150);
  border-radius: 8px;
  background: var(--gray-10);

  h3 {
    margin: 0 0 10px;
    color: var(--gray-900);
    font-size: 14px;
    font-weight: 600;
  }

  ul {
    margin: 0;
    padding-left: 18px;
  }

  li + li {
    margin-top: 6px;
  }
}
</style>
