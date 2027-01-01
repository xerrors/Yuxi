<template>
  <div class="knowledge-base-info-container">
    <ExtensionDetailLayout
      :active-key="activeTab"
      :tabs="visibleTabs"
      @update:active-key="handleActiveTabChange"
      :loading="detailLoading"
      :ready="isCurrentKnowledgeBaseLoaded && supportsDetail"
      empty-description="未找到知识库"
      class="knowledge-detail-layout"
    >
      <template #breadcrumb>
        <nav class="extension-detail-breadcrumb" aria-label="知识库详情导航">
          <button type="button" class="extension-detail-back" @click="backToKnowledgeBase">
            知识库
          </button>
          <ChevronRight :size="15" aria-hidden="true" />
          <span class="extension-detail-current" :title="knowledgeBase.name || kbId">
            {{ knowledgeBase.name || kbId }}
          </span>
        </nav>
      </template>

      <template #actions>
        <div class="extension-detail-actions">
          <a-space :size="8">
            <a-button
              type="text"
              aria-label="复制知识库 ID"
              title="复制知识库 ID"
              class="lucide-icon-btn extension-detail-action"
              @click="copyKnowledgeBaseId(knowledgeBase.kb_id)"
            >
              <Copy :size="14" />
              <span>复制 ID</span>
            </a-button>
            <a-button
              type="text"
              aria-label="MCP 接入"
              title="MCP 接入"
              class="lucide-icon-btn extension-detail-action"
              @click="mcpModalVisible = true"
            >
              <Plug :size="14" />
              <span>MCP 接入</span>
            </a-button>
            <a-button
              v-if="canManageKnowledgeBase"
              type="text"
              aria-label="配置知识库"
              title="配置知识库"
              class="lucide-icon-btn extension-detail-action"
              @click="showEditModal"
            >
              <FolderCog :size="14" />
              <span>配置</span>
            </a-button>
          </a-space>
        </div>
      </template>

      <template #panel-filetable>
        <div v-if="isMilvus" v-show="activeTab === 'filetable'" class="tab-panel file-panel">
          <div class="file-management-info">
            <div class="file-info-title">
              <div class="file-info-title-row">
                <div
                  v-if="canManageKnowledgeBase"
                  ref="uploadActionMenuRef"
                  class="file-action-dropdown"
                >
                  <button
                    type="button"
                    class="lucide-icon-btn extension-panel-action extension-panel-action-primary"
                    @click="uploadActionMenuOpen = !uploadActionMenuOpen"
                  >
                    <Upload :size="14" />
                    <span>上传</span>
                    <ChevronDown
                      :size="12"
                      class="file-action-chevron"
                      :class="{ 'is-open': uploadActionMenuOpen }"
                    />
                  </button>
                  <Transition name="file-action-menu">
                    <div v-if="uploadActionMenuOpen" class="file-action-menu">
                      <button type="button" class="file-action-menu-item" @click="showAddFilesModal('file')">
                        <Upload :size="14" />
                        <span>上传文件</span>
                      </button>
                      <button
                        type="button"
                        class="file-action-menu-item"
                        @click="showAddFilesModal('folder')"
                      >
                        <FolderUp :size="14" />
                        <span>上传文件夹</span>
                      </button>
                      <button
                        type="button"
                        class="file-action-menu-item"
                        @click="onCreateFolderAction"
                      >
                        <FolderPlus :size="14" />
                        <span>新建文件夹</span>
                      </button>
                    </div>
                  </Transition>
                </div>
              </div>
            </div>
            <div class="file-management-status">
              <a-button
                v-if="hasEmbeddingConfigError"
                type="text"
                class="embedding-config-trigger"
                aria-haspopup="dialog"
                :aria-expanded="embeddingConfigModalVisible"
                @click="embeddingConfigModalVisible = true"
              >
                <template #icon><CircleAlert :size="16" aria-hidden="true" /></template>
                配置异常
              </a-button>
              <KnowledgeFileSummary
                :stats="knowledgeBase.stats || {}"
                :can-manage="canManageKnowledgeBase"
                :busy="store.state.chunkLoading"
                :refreshing="refreshingStatistics"
                @filter="fileTableRef?.applyStatusFilter($event)"
                @parse-pending="confirmBatchParse"
                @index-pending="confirmBatchIndex"
                @refresh="refreshStatistics"
              />
            </div>
          </div>
          <FileTable
            ref="fileTableRef"
            :readonly="!canManageKnowledgeBase"
            @search="fileSearchModalVisible = true"
            @view-graph="viewFileGraph"
          />
        </div>
      </template>

      <template #panel-query>
        <div
          v-if="supportsDetail"
          v-show="activeTab === 'query'"
          class="tab-panel query-config-panel"
        >
          <QuerySection />
        </div>
      </template>

      <template #panel-graph>
        <div v-if="isMilvus && activeTab === 'graph'" class="tab-panel">
          <KnowledgeGraphSection
            :active="activeTab === 'graph'"
            :readonly="!canManageKnowledgeBase"
            :file-id="graphFileId"
            @file-change="handleGraphFileChange"
          />
        </div>
      </template>

      <template #panel-evaluation>
        <div v-if="isMilvus && activeTab === 'evaluation'" class="tab-panel evaluation-panel">
          <KnowledgeEvaluationWorkspace v-if="kbId" :kb-id="kbId" :can-manage="canManageKnowledgeBase" />
        </div>
      </template>
    </ExtensionDetailLayout>

    <a-modal
      v-model:open="embeddingConfigModalVisible"
      title="未配置 Embedding 模型"
      :width="480"
    >
      <div class="embedding-config-description">
        <p>文件可以上传和解析，但无法入库或进行向量检索。</p>
        <p>请联系管理员修复该知识库的模型配置后重试。</p>
      </div>
      <template #footer>
        <a-button @click="embeddingConfigModalVisible = false">关闭</a-button>
      </template>
    </a-modal>

    <FileDetailModal
      v-if="store.fileDetailFileId"
      v-model:open="store.state.fileDetailModalVisible"
      :kb-id="kbId"
      :file-id="store.fileDetailFileId"
      :editable="canManageKnowledgeBase && isMilvus"
      v-model:edit-requested="store.state.markdownEditRequested"
      @saved="handleMarkdownSaved"
      @closed="store.closeFileDetail"
    />

    <FileUploadModal
      v-model:visible="addFilesModalVisible"
      :folder-tree="folderTree"
      :current-folder-id="currentFolderId"
      :mode="addFilesMode"
      @success="onFileUploadSuccess"
    />

    <FileSearchModal
      v-model:open="fileSearchModalVisible"
      :kb-id="kbId"
      @select="onFileSearchSelect"
    />

    <KnowledgeMcpModal v-model:open="mcpModalVisible" :knowledge-base-id="kbId" />

    <a-modal
      v-model:open="editModalVisible"
      title="配置知识库"
      width="720px"
      :mask-closable="false"
      wrap-class-name="knowledge-base-edit-modal"
      :after-close="handleEditModalAfterClose"
    >
      <template #footer>
        <a-button key="close" @click="editModalVisible = false">关闭</a-button>
        <a-button key="submit" type="primary" :loading="editSaving" @click="handleEditSubmit">
          保存
        </a-button>
      </template>
      <a-form :model="editForm" :rules="rules" ref="editFormRef" layout="vertical">
        <a-tabs v-model:active-key="editModalTab" class="knowledge-base-edit-tabs">
          <a-tab-pane key="basic" tab="基础信息">
            <div class="knowledge-base-edit-tab-content">
              <a-form-item label="知识库名称" name="name" required>
                <a-input v-model:value="editForm.name" placeholder="请输入知识库名称" />
              </a-form-item>
              <a-form-item label="知识库描述" name="description">
                <AiTextarea
                  v-model="editForm.description"
                  :name="editForm.name"
                  :files="fileList"
                  placeholder="请输入知识库描述"
                  action-placement="header"
                  :rows="4"
                />
              </a-form-item>

              <a-form-item v-if="knowledgeBase?.embedding_model_spec" label="Embedding 模型">
                <div class="readonly-model-field">
                  <span class="readonly-model-value" :title="knowledgeBase.embedding_model_spec">
                    {{ knowledgeBase.embedding_model_spec }}
                  </span>
                  <span class="readonly-model-hint">创建后不可修改</span>
                </div>
              </a-form-item>

              <a-form-item v-if="!isConnector" name="chunk_preset_id">
                <template #label>
                  <span class="chunk-preset-label">
                    分块策略
                    <a-tooltip :title="editPresetDescription">
                      <QuestionCircleOutlined class="chunk-preset-help-icon" />
                    </a-tooltip>
                  </span>
                </template>
                <a-select
                  v-model:value="editForm.chunk_preset_id"
                  :options="chunkPresetOptions"
                  :loading="chunkPresetLoading"
                />
              </a-form-item>
              <template v-if="isDifyKb">
                <a-form-item label="Dify API URL" name="dify_api_url">
                  <a-input
                    v-model:value="editForm.dify_api_url"
                    placeholder="例如: https://api.dify.ai/v1"
                  />
                </a-form-item>
                <a-form-item label="Dify Token" name="dify_token">
                  <a-input-password
                    v-model:value="editForm.dify_token"
                    placeholder="请输入 Dify API Token"
                  />
                </a-form-item>
                <a-form-item label="Dataset ID" name="dify_dataset_id">
                  <a-input
                    v-model:value="editForm.dify_dataset_id"
                    placeholder="请输入 Dify dataset_id"
                  />
                </a-form-item>
              </template>

              <template v-if="knowledgeBase.kb_type === 'feishu'">
                <a-form-item label="User Access Token">
                  <a-input-password v-model:value="editForm.feishu_user_token" placeholder="留空保持现有凭证；过期时填入新的用户 Token" />
                </a-form-item>
                <a-form-item label="知识空间 ID">
                  <a-input v-model:value="editForm.feishu_space_id" placeholder="知识库设置 URL 中的数字 ID" />
                </a-form-item>
              </template>
              <template v-if="isNotionKb">
                <a-form-item label="Notion Token" name="notion_token">
                  <a-input-password
                    v-model:value="editForm.notion_token"
                    placeholder="留空则保持现有 Token 或使用环境变量"
                  />
                </a-form-item>
                <a-form-item label="Data Source ID" name="notion_data_source_id">
                  <a-input
                    v-model:value="editForm.notion_data_source_id"
                    placeholder="请输入 Notion data_source_id"
                  />
                </a-form-item>
                <a-form-item label="Notion API Version" name="notion_version">
                  <a-input v-model:value="editForm.notion_version" placeholder="2026-03-11" />
                </a-form-item>
              </template>
            </div>
          </a-tab-pane>

          <a-tab-pane key="permission" tab="权限配置">
            <div class="knowledge-base-edit-tab-content">
              <a-form-item v-if="editModalVisible && canManageKnowledgeBase" name="share_config">
                <a-form-item-rest>
                  <ShareConfigForm
                    ref="shareConfigFormRef"
                    v-model="editShareConfig"
                    :auto-select-user-dept="true"
                    :require-read-scope="true"
                  />
                </a-form-item-rest>
              </a-form-item>
            </div>
          </a-tab-pane>

          <a-tab-pane key="retrieval" tab="检索配置" force-render>
            <div class="knowledge-base-edit-tab-content retrieval-config-content">
              <p class="knowledge-base-edit-tab-description">
                调整当前知识库在检索测试和 Agent 使用时采用的参数。
              </p>
              <SearchConfigPanel v-if="editModalVisible" :key="kbId" ref="searchConfigPanelRef" :kb-id="kbId" />
            </div>
          </a-tab-pane>
        </a-tabs>
      </a-form>
    </a-modal>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useUserStore } from '@/modules/identity'
import { copyKnowledgeBaseId, useKnowledgeBaseStore } from '@/modules/knowledge'
import { useBackgroundJobsStore } from '@/modules/background-jobs/model/jobs'
import {
  BarChart3,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Copy,
  Plug,
  FileText,
  FolderCog,
  FolderPlus,
  FolderUp,
  Network,
  Search,
  Upload,
  CircleHelp as QuestionCircleOutlined
} from '@lucide/vue'
import { message } from 'ant-design-vue'
import ExtensionDetailLayout from '@/shared/ui/ExtensionDetailLayout.vue'
import FileTable from '@/modules/knowledge/ui/FileTable.vue'
import KnowledgeFileSummary from '@/modules/knowledge/ui/KnowledgeFileSummary.vue'
import FileUploadModal from '@/modules/knowledge/ui/FileUploadModal.vue'
import FileSearchModal from '@/modules/knowledge/ui/FileSearchModal.vue'
import KnowledgeMcpModal from '@/modules/knowledge/ui/KnowledgeMcpModal.vue'
import QuerySection from '@/modules/knowledge/ui/QuerySection.vue'
import SearchConfigPanel from '@/modules/knowledge/ui/SearchConfigPanel.vue'
import { cloneShareConfig, createGlobalReadShareConfig } from '@/modules/agents'
import AiTextarea from '@/modules/agents/ui/AiTextarea.vue'
import ShareConfigForm from '@/modules/agents/ui/ShareConfigForm.vue'
import { useChunkPresetOptions } from '@/modules/knowledge/model/useChunkPresetOptions'
import { DEFAULT_CHUNK_PRESET_ID } from '@/modules/knowledge/model/chunkUtils'
import { kbUtils } from '@/modules/knowledge/model/kb_utils'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'

const FileDetailModal = createAsyncPanel(() => import('@/modules/knowledge/ui/FileDetailModal.vue'))
const KnowledgeGraphSection = createAsyncPanel(
  () => import('@/modules/knowledge/ui/KnowledgeGraphSection.vue')
)
const KnowledgeEvaluationWorkspace = createAsyncPanel(
  () => import('@/modules/knowledge/ui/KnowledgeEvaluationWorkspace.vue')
)

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const store = useKnowledgeBaseStore()
const jobsStore = useBackgroundJobsStore()
const {
  chunkPresetSelectOptions: chunkPresetOptions,
  chunkPresetLoading,
  loadChunkPresetOptions,
  getChunkPresetDescription
} = useChunkPresetOptions()

const kbId = computed(() => store.kbId)
const knowledgeBase = computed(() => store.knowledgeBase)
const detailStatus = ref('loading')
const detailLoading = computed(() => detailStatus.value === 'loading')
const isCurrentKnowledgeBaseLoaded = computed(() =>
  detailStatus.value === 'ready' && knowledgeBase.value?.kb_id === kbId.value
)
const canManageKnowledgeBase = computed(() =>
  isCurrentKnowledgeBaseLoaded.value && knowledgeBase.value?.can_manage === true
)
const hasEmbeddingConfigError = computed(
  () => isCurrentKnowledgeBaseLoaded.value && kbUtils.isEmbeddingModelMissing(knowledgeBase.value)
)
const embeddingConfigModalVisible = ref(false)
watch([kbId, hasEmbeddingConfigError], () => {
  embeddingConfigModalVisible.value = false
})
const kbType = computed(() =>
  isCurrentKnowledgeBaseLoaded.value ? knowledgeBase.value.kb_type?.toLowerCase() || 'milvus' : ''
)
const supportsDetail = computed(() => kbUtils.supportsKnowledgeBaseDetail(knowledgeBase.value))
const isMilvus = computed(() => kbType.value === 'milvus')
const isDifyKb = computed(() => kbType.value === 'dify')
const isNotionKb = computed(() => kbType.value === 'notion')
const isConnector = computed(
  () => isCurrentKnowledgeBaseLoaded.value && kbUtils.isReadOnlyKnowledgeBase(knowledgeBase.value)
)
const tabs = computed(() => {
  if (isMilvus.value) {
    return [
      { key: 'filetable', label: '文件管理', icon: FileText },
      {
        key: 'query', label: '检索测试', icon: Search,
        // 只有已开启自动生成的库需要在后台观察文件数量变化。
        forceRender: canManageKnowledgeBase.value && Boolean(knowledgeBase.value.additional_params?.auto_generate_questions)
      },
      { key: 'graph', label: '知识图谱', icon: Network },
      { key: 'evaluation', label: '评估', icon: BarChart3 }
    ]
  }

  return [{ key: 'query', label: '检索测试', icon: Search }]
})

const visibleTabs = computed(() =>
  canManageKnowledgeBase.value
    ? tabs.value
    : tabs.value.filter((tab) => ['filetable', 'query', 'graph'].includes(tab.key))
)
const activeTab = ref('filetable')

watch(
  () => [kbId.value, route.query.section, visibleTabs.value, isCurrentKnowledgeBaseLoaded.value],
  ([newKbId, requestedTab, availableTabs, loaded]) => {
    if (!newKbId) return
    const fallbackTab = availableTabs[0]?.key || 'query'
    activeTab.value = availableTabs.some((tab) => tab.key === requestedTab)
      ? requestedTab
      : fallbackTab

    if (loaded && requestedTab && requestedTab !== activeTab.value) {
      router.replace({ query: { ...route.query, section: activeTab.value } })
    }
  },
  { immediate: true }
)

const handleActiveTabChange = (tab) => {
  if (!visibleTabs.value.some((item) => item.key === tab)) return
  activeTab.value = tab
  if (route.query.section !== tab) {
    router.replace({ query: { ...route.query, section: tab } })
  }
}

const graphFileId = computed(() =>
  typeof route.query.file_id === 'string' ? route.query.file_id : null
)

/** 通过路由保存图谱文件范围，支持刷新和返回。 */
const handleGraphFileChange = (fileId) => {
  router.replace({ query: { ...route.query, file_id: fileId || undefined } })
}

/** 进入文件图谱，由图谱页展示当前结果和可用操作。 */
const viewFileGraph = (file) => {
  router.push({ query: { ...route.query, section: 'graph', file_id: file.file_id } })
}

/** 只有保存作业成功才重新读取文件列表和统计。 */
const handleMarkdownSaved = async () => {
  try {
    await store.refreshFilesAndInfo()
  } catch (error) {
    message.warning(error.message || 'Markdown 已保存，文件列表刷新失败，请手动刷新')
  }
}

const refreshingStatistics = ref(false)
/** 复用详情读取接口刷新已有统计，不重新计数或写入 metadata。 */
const refreshStatistics = async () => {
  if (refreshingStatistics.value) return
  refreshingStatistics.value = true
  try {
    await store.getKnowledgeBaseInfo(undefined, true)
  } finally {
    refreshingStatistics.value = false
  }
}

const pendingParseCount = computed(() => {
  return Number(store.knowledgeBase.stats?.pending_parse_count || 0)
})

const pendingIndexCount = computed(() => {
  return Number(store.knowledgeBase.stats?.pending_index_count || 0)
})

const confirmBatchParse = () => {
  const count = pendingParseCount.value
  if (count <= 0) {
    message.info('没有待解析文档')
    return
  }

  const opened = fileTableRef.value?.startPendingParse?.(count)
  if (!opened) {
    message.error('文件列表尚未加载完成，请稍后再试')
  }
}

const confirmBatchIndex = () => {
  const count = pendingIndexCount.value
  if (count <= 0) {
    message.info('没有待入库文档')
    return
  }

  const opened = fileTableRef.value?.startPendingIndex?.(count)
  if (!opened) {
    message.error('文件列表尚未加载完成，请稍后再试')
  }
}

const searchConfigPanelRef = ref(null)

const addFilesModalVisible = ref(false)
const fileSearchModalVisible = ref(false)
const mcpModalVisible = ref(false)

const onFileSearchSelect = (file) => {
  if (file?.file_id) {
    store.openFileDetail(file.file_id)
  }
}
const currentFolderId = ref(null)
const addFilesMode = ref('file')
const fileTableRef = ref(null)

const uploadActionMenuRef = ref(null)
const uploadActionMenuOpen = ref(false)

const showAddFilesModal = (mode) => {
  uploadActionMenuOpen.value = false
  if (!canManageKnowledgeBase.value) return
  currentFolderId.value = store.fileBrowser.parentId
  addFilesMode.value = mode
  addFilesModalVisible.value = true
}

const onCreateFolderAction = () => {
  uploadActionMenuOpen.value = false
  fileTableRef.value?.showCreateFolderModal()
}

const onUploadMenuOutsideClick = (event) => {
  if (uploadActionMenuRef.value && !uploadActionMenuRef.value.contains(event.target)) {
    uploadActionMenuOpen.value = false
  }
}

const folderTree = computed(() => {
  const roots = []
  let currentLevel = roots
  for (const item of (store.folderBreadcrumbs || []).slice(1)) {
    const node = {
      file_id: item.file_id,
      filename: item.filename,
      is_folder: true,
      children: []
    }
    currentLevel.push(node)
    currentLevel = node.children
  }
  return roots
})

const onFileUploadSuccess = () => {
  jobsStore.loadJobs()
}

watch(
  [() => route.params.kbId, () => userStore.accessIdentity],
  async ([nextKbId], _, onCleanup) => {
    // 反复进入同一知识库时，旧请求也不能结束当前加载或触发编辑入口。
    let current = true
    onCleanup(() => { current = false })
    detailStatus.value = 'loading'
    try {
      if (!nextKbId || !userStore.isLoggedIn || !userStore.isAdmin) return
      const loaded = await store.openKnowledgeBase(nextKbId)
      if (!current || loaded === false) return
      detailStatus.value = 'ready'
      if (isCurrentKnowledgeBaseLoaded.value && !supportsDetail.value) {
        if (route.query.action === 'edit' && canManageKnowledgeBase.value) return
        await router.replace({ path: '/extensions', query: { tab: 'knowledge' } })
        return
      }
    } finally {
      if (current && detailLoading.value) detailStatus.value = 'error'
    }
  },
  { immediate: true }
)

const backToKnowledgeBase = () => {
  router.push({ path: '/extensions', query: { tab: 'knowledge' } })
}

const editModalVisible = ref(false)
const editModalTab = ref('basic')
const editSaving = ref(false)
const editFormRef = ref(null)
const shareConfigFormRef = ref(null)
const editShareConfig = ref(createGlobalReadShareConfig())
const emptyEditForm = {
  name: '',
  description: '',
  chunk_preset_id: DEFAULT_CHUNK_PRESET_ID,
  dify_api_url: '',
  dify_token: '',
  dify_dataset_id: '',
  feishu_user_token: '',
  feishu_space_id: '',
  notion_token: '',
  notion_data_source_id: '',
  notion_version: '2026-03-11'
}
const editForm = reactive({ ...emptyEditForm })

// 关闭后旧校验或检索保存的回执不能再触发基本信息与权限写入。
let editRevision = 0
watch([kbId, () => userStore.accessIdentity, canManageKnowledgeBase], () => {
  editModalVisible.value = false
}, { flush: 'sync' })
watch(editModalVisible, (visible) => {
  if (visible) return
  editRevision++
  editSaving.value = false
  Object.assign(editForm, emptyEditForm)
  editShareConfig.value = createGlobalReadShareConfig()
}, { flush: 'sync' })

const rules = {
  name: [{ required: true, message: '请输入知识库名称' }]
}

const editPresetDescription = computed(() => getChunkPresetDescription(editForm.chunk_preset_id))
const fileList = computed(() => {
  return (store.documentFiles || []).map((f) => f.filename).filter(Boolean)
})

const handleEditModalAfterClose = () => {
  if (!editModalVisible.value && isCurrentKnowledgeBaseLoaded.value && !supportsDetail.value) {
    backToKnowledgeBase()
  }
}

const showEditModal = () => {
  if (!canManageKnowledgeBase.value) return
  if (!isConnector.value) void loadChunkPresetOptions()
  editModalTab.value = 'basic'
  editForm.name = knowledgeBase.value.name || ''
  editForm.description = knowledgeBase.value.description || ''
  editForm.chunk_preset_id =
    knowledgeBase.value.additional_params?.chunk_preset_id || DEFAULT_CHUNK_PRESET_ID
  editForm.dify_api_url = knowledgeBase.value.additional_params?.dify_api_url || ''
  editForm.dify_token = knowledgeBase.value.additional_params?.dify_token || ''
  editForm.dify_dataset_id = knowledgeBase.value.additional_params?.dify_dataset_id || ''
  editForm.feishu_user_token = ''
  editForm.feishu_space_id = knowledgeBase.value.additional_params?.feishu_space_id || ''
  editForm.notion_token = ''
  editForm.notion_data_source_id = knowledgeBase.value.additional_params?.notion_data_source_id || ''
  editForm.notion_version = knowledgeBase.value.additional_params?.notion_version || '2026-03-11'
  editShareConfig.value = cloneShareConfig(knowledgeBase.value.share_config) || createGlobalReadShareConfig()
  editModalVisible.value = true
}

watch(
  () => [route.query.action, detailLoading.value, isCurrentKnowledgeBaseLoaded.value],
  ([action, loading, loaded]) => {
    if (action !== 'edit' || loading || !loaded || !canManageKnowledgeBase.value) return
    showEditModal()
    router.replace({ path: route.path, query: { ...route.query, action: undefined } })
  },
  { immediate: true }
)

const handleEditSubmit = async () => {
  if (!editModalVisible.value || !canManageKnowledgeBase.value) return
  const revision = editRevision
  const submittedKbId = kbId.value
  const form = { ...editForm }
  const shareConfig = cloneShareConfig(editShareConfig.value)
  const kbType = knowledgeBase.value.kb_type
  const searchConfigPanel = searchConfigPanelRef.value
  editSaving.value = true
  try {
    await editFormRef.value.validate()
    if (revision !== editRevision) return

    if (shareConfigFormRef.value) {
      const validation = shareConfigFormRef.value.validate()
      if (!validation.valid) {
        editModalTab.value = 'permission'
        message.warning(validation.message)
        return
      }
    }

    const updateData = {
      name: form.name,
      description: form.description,
      additional_params: {},
      share_config: shareConfig
    }

    if (kbType === 'dify') {
      if (
        !form.dify_api_url?.trim() ||
        !form.dify_token?.trim() ||
        !form.dify_dataset_id?.trim()
      ) {
        editModalTab.value = 'basic'
        message.error('请完整填写 Dify API URL、Token 和 Dataset ID')
        return
      }
      if (!form.dify_api_url.trim().endsWith('/v1')) {
        editModalTab.value = 'basic'
        message.error('Dify API URL 必须以 /v1 结尾')
        return
      }
      updateData.additional_params = {
        dify_api_url: form.dify_api_url.trim(),
        dify_token: form.dify_token.trim(),
        dify_dataset_id: form.dify_dataset_id.trim()
      }
    } else if (kbType === 'feishu') {
      if (!/^[0-9]+$/.test(form.feishu_space_id.trim())) {
        editModalTab.value = 'basic'
        message.error('请填写数字知识空间 ID')
        return
      }
      updateData.additional_params = { feishu_space_id: form.feishu_space_id.trim() }
      if (form.feishu_user_token.trim()) {
        updateData.additional_params.feishu_user_token = form.feishu_user_token.trim()
      }
    } else if (kbType === 'notion') {
      if (!form.notion_data_source_id?.trim()) {
        editModalTab.value = 'basic'
        message.error('请填写 Notion Data Source ID')
        return
      }
      updateData.additional_params = {
        notion_data_source_id: form.notion_data_source_id.trim(),
        notion_version: form.notion_version?.trim() || '2026-03-11'
      }
      if (form.notion_token?.trim()) {
        updateData.additional_params.notion_token = form.notion_token.trim()
      }
    } else {
      updateData.additional_params = {
        chunk_preset_id: form.chunk_preset_id || DEFAULT_CHUNK_PRESET_ID
      }
    }

    if (searchConfigPanel?.hasChanges?.()) {
      const searchConfigSaved = await searchConfigPanel.save({ notify: false })
      if (revision !== editRevision) return
      if (searchConfigSaved === false) {
        editModalTab.value = 'retrieval'
        return
      }
    }

    await store.updateKnowledgeBaseInfo(submittedKbId, updateData)
  } catch (err) {
    if (revision !== editRevision) return
    editModalTab.value = 'basic'
    console.error('表单验证失败:', err)
  } finally {
    if (revision === editRevision) editSaving.value = false
  }
}

onMounted(() => {
  document.addEventListener('click', onUploadMenuOutsideClick)
})

onBeforeUnmount(() => {
  editRevision++
  store.closeKnowledgeBase()
  document.removeEventListener('click', onUploadMenuOutsideClick)
})
</script>

<style lang="less" scoped>

.knowledge-base-info-container,
.knowledge-detail-layout {
  width: 100%;
  height: 100%;
  min-height: 0;
}

.knowledge-base-info-container {
  display: flex;
  flex-direction: column;
}

.knowledge-detail-layout {
  flex: 1;
}

.panel-section() {
  display: flex;
  flex-direction: column;
  border-radius: 4px;
  transition: all 0.3s;
  min-height: 0;
}

.tab-panel {
  flex: 1;
  min-height: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  padding: 16px var(--page-padding);

  :deep(.query-section),
  :deep(.graph-section) {
    .panel-section();
  }

  :deep(.graph-section) {
    border: 1px solid var(--gray-100);
    border-radius: 12px;
  }
}

.file-panel {
  gap: 8px;
}

.query-config-panel {
  overflow: hidden;

  :deep(.query-section) {
    flex: 1;
    min-width: 0;
  }
}

.evaluation-panel {
  padding: 0;
}

.file-management-info {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  flex-shrink: 0;
}

.file-management-status {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.embedding-config-trigger {
  color: var(--color-error-700);
  font-size: 12px;

  &:hover {
    color: var(--color-error-700);
    background: var(--color-error-50);
  }
}

.embedding-config-description {
  color: var(--color-text-secondary);
  line-height: 1.7;

  p:last-child {
    margin-bottom: 0;
  }
}

.file-info-title {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 180px;
}

.file-info-title-row {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.file-action-dropdown {
  position: relative;

  .extension-panel-action {
    min-height: 32px;
    font-size: 14px;
  }
}

.file-action-chevron {
  transition: transform 0.15s ease;

  &.is-open {
    transform: rotate(180deg);
  }
}

.file-action-menu {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  z-index: 20;
  min-width: 130px;
  padding: 4px;
  background: var(--gray-0);
  border: 1px solid var(--gray-200);
  border-radius: 8px;
  box-shadow: 0 4px 16px var(--shadow-2);
}

.file-action-menu-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 7px 10px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--gray-700);
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background 0.12s ease,
    color 0.12s ease;

  &:hover {
    background: var(--gray-100);
    color: var(--gray-900);
  }

  &:active {
    transform: scale(0.97);
  }
}

.file-action-menu-enter-active {
  transition:
    opacity 0.16s ease,
    transform 0.22s cubic-bezier(0.16, 1, 0.3, 1);
}

.file-action-menu-leave-active {
  transition:
    opacity 0.12s ease,
    transform 0.16s ease;
}

.file-action-menu-enter-from,
.file-action-menu-leave-to {
  opacity: 0;
  transform: translateY(-6px) scale(0.96);
}

.knowledge-base-edit-tabs :deep(.ant-tabs-nav) {
  margin-bottom: 20px;
}

.knowledge-base-edit-tab-content {
  min-height: 360px;
}

.knowledge-base-edit-tab-description {
  margin: 0 0 16px;
  color: var(--gray-500);
  font-size: 13px;
  line-height: 1.5;
}

.retrieval-config-content {
  min-width: 0;
  padding: 0;
  overflow-x: hidden;
}

:global(.knowledge-base-edit-modal .ant-modal-body) {
  max-height: min(680px, 70vh);
  overflow-y: auto;
}

.chunk-preset-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.readonly-model-field {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  box-sizing: border-box;
  padding: 7px 11px;
  border: 1px solid var(--gray-200);
  border-radius: 6px;
  background: var(--gray-25);
}

.readonly-model-value {
  min-width: 0;
  overflow: hidden;
  color: var(--gray-800);
  font-family: var(--mono-font, ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.readonly-model-hint {
  flex: 0 0 auto;
  color: var(--gray-500);
  font-size: 12px;
  white-space: nowrap;
}

.chunk-preset-help-icon {
  color: var(--gray-500);
  cursor: help;
  font-size: 14px;
}

@media (max-width: 1024px) {
  .knowledge-base-edit-tab-content {
    min-height: 320px;
  }
}

@media (max-width: 767px) {
  .extension-detail-actions :deep(.extension-detail-action span) {
    display: none;
  }

  .retrieval-config-content :deep(.ant-col) {
    max-width: 100%;
    flex: 0 0 100%;
  }
}
</style>

<style lang="less">
@media (max-width: 767px) {
  .app-layout:has(.knowledge-base-info-container) {
    min-width: 0;
  }
}
</style>
