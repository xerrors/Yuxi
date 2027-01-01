<template>
  <div class="file-table-container">
    <a-modal
      :open="Boolean(fileGraphClearTarget)"
      title="清除文件图谱"
      ok-text="清除图谱"
      cancel-text="取消"
      :ok-button-props="{ danger: true }"
      :confirm-loading="Boolean(clearingGraphFileId)"
      :cancel-button-props="{ disabled: Boolean(clearingGraphFileId) }"
      :closable="!clearingGraphFileId"
      :keyboard="!clearingGraphFileId"
      :mask-closable="false"
      @ok="submitClearFileGraph"
      @cancel="fileGraphClearTarget = null"
    >
      将清除“{{ fileGraphClearTarget?.row.filename }}”的抽取结果。全库图谱和图增强检索会暂停，需要重建全库图谱。原件、Markdown、分块和普通检索不受影响。
    </a-modal>
    <a-modal
      :open="Boolean(configTarget)"
      :title="configTarget?.title"
      :closable="!documentReparseSubmitting"
      :keyboard="!documentReparseSubmitting"
      :mask-closable="!documentReparseSubmitting"
      :width="isIndexConfig ? 600 : 560"
      @cancel="closeConfig"
    >
      <template #footer>
        <a-button key="back" :disabled="documentReparseSubmitting" @click="closeConfig">
          取消
        </a-button>
        <a-button
          key="submit"
          type="primary"
          :loading="configLoading"
          :disabled="lock || readonly || !configTarget"
          @click="handleConfigConfirm"
        >
          {{ isIndexConfig ? '开始入库' : configTarget?.kind === 'reparse' ? '重新解析' : '开始解析' }}
        </a-button>
      </template>
      <div v-if="configTarget" :class="isIndexConfig ? 'index-params' : 'parse-params'">
        <a-alert
          v-if="isIndexConfig"
          type="warning"
          show-icon
          message="若替换已有分块，全库图谱和图增强检索将暂停，需管理员重建。"
        />
        <a-alert
          v-if="configTarget.kind === 'reparse'"
          type="warning"
          show-icon
          message="重新解析失败时，原版本仍可用。新正文发布后，旧正文、解析图片、分块和检索索引将被移除，全库图谱会暂停。请重新入库并重建全库图谱。"
          class="parse-pending-alert"
        />
        <a-alert
          v-if="configTarget.kind === 'pending'"
          :class="isIndexConfig ? 'index-pending-alert' : 'parse-pending-alert'"
          type="info"
          show-icon
          :message="`将提交 ${configTarget.total.toLocaleString('zh-CN')} 个待${isIndexConfig ? '入库' : '解析'}文件，任务会在后台按批处理，可在文件列表查看处理状态。`"
        />
        <ChunkParamsConfig
          v-if="isIndexConfig"
          :temp-chunk-params="configTarget.params"
          :allow-preset-follow-default="true"
          :knowledge-base-preset-id="
            store.knowledgeBase?.additional_params?.chunk_preset_id || 'general'
          "
        />
        <div v-else class="setting-item">
          <div class="setting-label">OCR 引擎（仅应用于 PDF/图片文件）</div>
          <div class="setting-content">
            <OCRSelector
              v-model="configTarget.params.ocr_engine"
              :disabled="configLoading"
              @change="configTarget.ocrTouched = true"
              @options-loaded="handleOcrOptionsLoaded"
            />
          </div>
          <p class="param-description">选择用于识别 PDF 和图片中文字的 OCR 引擎</p>
        </div>
      </div>
    </a-modal>

    <a-modal
      :open="!!folderDialog"
      :title="folderDialog?.renameId ? '重命名文件夹' : '新建文件夹'"
      :confirm-loading="folderDialog?.saving"
      @cancel="folderDialog = null"
      @ok="saveFolder"
    >
      <a-input
        v-if="folderDialog"
        v-model:value="folderDialog.name"
        aria-label="文件夹名称"
        placeholder="请输入文件夹名称"
        @pressEnter="saveFolder"
      />
    </a-modal>

    <FileBrowserTable
      class="knowledge-file-browser"
      :rows="files"
      :columns="columnsCompact"
      row-key="file_id"
      :breadcrumbs="fileBreadcrumbItems"
      :loading="store.fileBrowser.loading"
      :pagination="tablePagination"
      :selection="tableSelection"
      :scroll="{ x: 868 }"
      :empty-text="store.fileBrowser.error || '暂无文件'"
      refreshable
      :refreshing="refreshing"
      :breadcrumb-droppable="canUseFileMutations"
      @refresh="handleRefresh"
      @open-row="handleOpenRow"
      @breadcrumb-click="handleBreadcrumbPayloadClick"
      @breadcrumb-drop="handleBreadcrumbDrop"
      @table-change="handleBrowserTableChange"
    >
      <template #breadcrumb-suffix>
        <span v-if="isFilteredView" class="file-breadcrumb-filter">
          <Filter :size="12" aria-hidden="true" />
          {{ currentStatusLabel || '筛选结果' }}
        </span>
      </template>

      <template #toolbar-actions>
        <div class="panel-actions">
          <button
            type="button"
            class="lucide-icon-btn extension-panel-action extension-panel-action-secondary file-table-search-button"
            @click="emit('search')"
          >
            <Search :size="14" />
            <span>搜索文件</span>
          </button>

          <div class="panel-actions-default">
            <a-dropdown trigger="click">
              <a-button
                type="text"
                class="panel-action-btn"
                :class="{ active: statusFilter !== 'all' }"
                title="筛选状态"
              >
                <template #icon><Filter size="16" /></template>
              </a-button>
              <template #overlay>
                <a-menu :selectedKeys="[statusFilter]" @click="handleStatusMenuClick">
                  <a-menu-item key="all">全部状态</a-menu-item>
                  <a-menu-item v-for="opt in statusOptions" :key="opt.value">
                    {{ opt.label }}
                  </a-menu-item>
                </a-menu>
              </template>
            </a-dropdown>

            <a-button
              type="text"
              v-if="!readonly"
              @click="toggleSelectionMode"
              title="多选"
              class="panel-action-btn"
              :class="{ active: isSelectionMode }"
            >
              <template #icon><CheckSquare size="16" /></template>
            </a-button>
          </div>

          <a-dropdown
            trigger="click"
            v-model:open="overflowMenuOpen"
            :overlayStyle="{ minWidth: '220px' }"
            overlayClassName="panel-overflow-popover"
          >
            <a-button type="text" class="panel-action-btn overflow-trigger" title="更多">
              <template #icon><MoreHorizontal size="16" /></template>
            </a-button>
            <template #overlay>
              <div class="overflow-menu-panel" @click.stop>
                <div class="overflow-actions">
                  <div
                    class="overflow-action-item"
                    :class="{ 'is-loading': refreshing }"
                    @click="handleRefresh"
                  >
                    <ListRestart size="16" :class="{ spin: refreshing }" />
                    <span>刷新</span>
                  </div>

                  <a-dropdown trigger="click" placement="bottomLeft">
                    <div class="overflow-action-item" :class="{ active: statusFilter !== 'all' }">
                      <Filter size="16" />
                      <span>筛选</span>
                      <span class="overflow-action-hint">{{ currentStatusLabel }}</span>
                    </div>
                    <template #overlay>
                      <a-menu :selectedKeys="[statusFilter]" @click="handleStatusMenuClick">
                        <a-menu-item key="all">全部状态</a-menu-item>
                        <a-menu-item v-for="opt in statusOptions" :key="opt.value">
                          {{ opt.label }}
                        </a-menu-item>
                      </a-menu>
                    </template>
                  </a-dropdown>

                  <div
                    class="overflow-action-item"
                    :class="{ active: isSelectionMode }"
                    v-if="!readonly"
                    @click="toggleSelectionMode"
                  >
                    <CheckSquare size="16" />
                    <span>多选</span>
                  </div>
                </div>
              </div>
            </template>
          </a-dropdown>
        </div>
      </template>

      <template #before-table>
        <div class="batch-actions" v-if="!readonly && isSelectionMode">
          <div class="batch-info">
            <a-checkbox
              :checked="isAllSelected"
              :indeterminate="isPartiallySelected"
              :disabled="lock"
              @change="onSelectAllChange"
              style="margin-right: 8px"
            />
            <span>{{ selectedRowKeys.length }} 项</span>
          </div>
          <div style="display: flex; gap: 2px">
            <a-button
              type="link"
              @click="handleBatchParse"
              :loading="chunkLoading"
              :disabled="!canBatchParse"
              :icon="h(FileText, { size: 16 })"
            >
              批量解析
            </a-button>
            <a-button
              type="link"
              @click="handleBatchIndex"
              :loading="chunkLoading"
              :disabled="!canBatchIndex"
              :icon="h(Database, { size: 16 })"
            >
              {{ batchIndexButtonLabel }}
            </a-button>
            <a-button
              type="link"
              danger
              @click="handleBatchDelete"
              :loading="batchDeleting"
              :disabled="!canBatchDelete"
              :icon="h(Trash2, { size: 16 })"
            >
              {{ isFilteredView ? '请到文件所在目录删除' : '批量删除' }}
            </a-button>
          </div>
        </div>
      </template>

      <template #name="{ row }">
        <span
          class="file-name-cell"
          :class="{
            'is-dragging': draggedRecord?.file_id === row.file_id,
            'is-drop-target': dragOverFolderId === row.file_id
          }"
          :draggable="canDragRow(row)"
          @dragstart="handleDragStart($event, row)"
          @dragover="handleDragOver($event, row)"
          @dragleave="handleDragLeave($event, row)"
          @drop.stop="handleDrop($event, row)"
          @dragend="resetDragState"
        >
          <template v-if="row.is_folder">
            <span class="folder-row" :title="row.filename" @click.stop="openFolder(row)">
              <FileTypeIcon is-dir :size="16" :style="{ marginRight: '8px' }" />
              <span class="file-name-text">{{ row.filename }}</span>
            </span>
          </template>
          <a-button
            v-else
            class="main-btn"
            type="link"
            :title="row.displayName || row.filename"
            @click.stop="openFileDetail(row)"
          >
            <FileTypeIcon
              :name="row.displayName || row.filename"
              :size="16"
              :style="{ marginRight: '8px' }"
            />
            <span class="file-name-text">{{ row.displayName || row.filename }}</span>
          </a-button>
        </span>
      </template>

      <template #status="{ row, text }">
        <div class="file-status-cell">
          <template v-if="!row.is_folder">
            <span v-if="row.has_active_chunks && !isIndexedStatus(row.status)" class="published-index">
              已入库
            </span>
            <a-popover
              v-if="isTerminalFileFailure(row)"
              :open="Boolean(failurePopoverVisibleMap[row.file_id])"
              @open-change="setFailureDetailOpen(row.file_id, $event)"
              :trigger="['hover', 'click']"
              :mouse-enter-delay="0.2"
              :mouse-leave-delay="0.15"
              placement="topRight"
            >
              <button
                :id="`file-failure-trigger-${row.file_id}`"
                type="button"
                class="file-status-pill file-status-failure"
                :aria-label="`${getFileStatusLabel(row)}，查看失败原因`"
                :aria-expanded="Boolean(failurePopoverVisibleMap[row.file_id])"
                :aria-describedby="`file-failure-reason-${row.file_id}`"
                @click.stop
                @keydown.esc.stop="closeFailureDetail(row.file_id)"
                @keydown.tab="focusFailureReason($event, row.file_id)"
              >
                <span class="file-status-icon" aria-hidden="true">
                  <component :is="getStatusIcon(text)" />
                </span>
                <span>{{ getFileStatusLabel(row) }}</span>
              </button>
              <template #content>
                <div
                  :id="`file-failure-content-${row.file_id}`"
                  class="file-failure-content"
                  @keydown.esc.stop="closeFailureDetail(row.file_id)"
                  @focusout="leaveFailureDetail($event, row.file_id)"
                >
                  <strong class="file-failure-heading">失败原因</strong>
                  <pre
                    :id="`file-failure-reason-${row.file_id}`"
                    class="file-error-message"
                    tabindex="0"
                    @keydown.shift.tab.prevent="closeFailureDetail(row.file_id)"
                    >{{ fileFailureReason(row) }}</pre>
                  <a-button
                    v-if="!readonly && hasStatusAction(row)"
                    type="link"
                    size="small"
                    class="file-failure-retry"
                    :disabled="lock"
                    @click.stop="handleStatusAction(row)"
                  >
                    {{ getStatusActionTitle(row) }}
                  </a-button>
                </div>
              </template>
            </a-popover>
            <button
              v-else-if="!readonly && hasStatusAction(row)"
              type="button"
              :class="['file-status-pill', 'file-status-action', getStatusTone(text)]"
              :disabled="lock"
              :title="getStatusActionTitle(row)"
              @click.stop="handleStatusAction(row)"
            >
              <span v-if="getStatusIcon(text)" class="file-status-icon">
                <component :is="getStatusIcon(text)" />
              </span>
              <span>{{ getFileStatusLabel(row) }}</span>
            </button>
            <span v-else :class="['file-status-pill', getStatusTone(text)]">
              <span v-if="getStatusIcon(text)" class="file-status-icon">
                <component :is="getStatusIcon(text)" />
              </span>
              <span>{{ getFileStatusLabel(row) }}</span>
            </span>
          </template>
        </div>
      </template>

      <template #cell-content_amount="{ row }">
        <span v-if="row.is_folder" class="file-content-amount">-</span>
        <a-tooltip v-else :title="formatChunkAmount(row)">
          <span class="file-content-amount">{{ formatTokenAmount(row) }}</span>
        </a-tooltip>
      </template>

      <template #cell-created_by="{ row }">
        <span v-if="!row.created_by" class="file-creator-empty">-</span>
        <a-tooltip v-else :title="row.created_by_name || row.created_by">
          <span class="file-creator">
            <FallbackAvatar
              :src="row.created_by_avatar"
              :name="row.created_by_name || row.created_by"
              :seed="row.created_by"
              kind="user"
              :size="24"
              :alt="row.created_by_name || row.created_by"
            />
            <span class="file-creator-name">{{ row.created_by_name || row.created_by }}</span>
          </span>
        </a-tooltip>
      </template>

      <template #cell-created_at="{ text }">
        <span class="file-time-cell">
          {{ formatFileTableTime(text) }}
        </span>
      </template>

      <template #row-actions="{ row }">
        <div class="table-row-actions">
          <a-popover
            placement="bottomRight"
            trigger="click"
            overlayClassName="file-action-popover"
            v-model:open="popoverVisibleMap[row.file_id]"
          >
            <template #content>
              <div class="file-action-list">
                <template v-if="row.is_folder">
                  <a-button
                    v-if="canUseFileMutations"
                    type="text"
                    block
                    @click="showRenameFolderModal(row)"
                  >
                    <template #icon><Pencil size="14" /></template>
                    重命名
                  </a-button>
                  <a-button
                    v-if="!readonly"
                    type="text"
                    block
                    @click="showCreateFolderModal(row.file_id)"
                  >
                    <template #icon><FolderPlus size="14" /></template>
                    新建子文件夹
                  </a-button>
                  <a-button
                    v-if="!readonly"
                    type="text"
                    block
                    danger
                    :disabled="!canUseFileMutations"
                    @click="handleDeleteFile(row)"
                  >
                    <template #icon><Trash2 size="14" /></template>
                    删除文件夹
                  </a-button>
                </template>
                <template v-else>
                  <a-button type="text" block @click="viewFileGraph(row)">
                    <template #icon><Network size="14" /></template>
                    查看图谱
                  </a-button>
                  <a-button
                    v-if="canManageMilvus"
                    type="text"
                    block
                    danger
                    :disabled="!canClearFileGraph(row)"
                    :loading="clearingGraphFileId === row.file_id"
                    @click="handleClearFileGraph(row)"
                  >
                    <template #icon><Eraser size="14" aria-hidden="true" /></template>
                    清除图谱
                  </a-button>
                  <a-button
                    type="text"
                    block
                    @click="handleDownloadFile(row)"
                    :disabled="lock || !canDownloadFile(row)"
                  >
                    <template #icon><Download size="14" /></template>
                    下载文件
                  </a-button>

                  <a-button
                    v-if="canManageMilvus"
                    type="text"
                    block
                    :disabled="!canModifyStableFile(row)"
                    @click="editFileMarkdown(row)"
                  >
                    <template #icon><Pencil size="14" aria-hidden="true" /></template>
                    编辑文件
                  </a-button>

                  <!-- Parse Action -->
                  <a-button
                    v-if="!readonly && canParseFile(row)"
                    type="text"
                    block
                    @click="handleParseFile(row)"
                    :disabled="lock"
                  >
                    <template #icon><FileText size="14" /></template>
                    {{ getFilePrimaryAction(row)?.label || '解析文件' }}
                  </a-button>

                  <!-- Index Action -->
                  <a-button
                    v-if="!readonly && canIndexFile(row)"
                    type="text"
                    block
                    @click="handleIndexFile(row)"
                    :disabled="lock"
                  >
                    <template #icon>
                      <RotateCw v-if="canReindexFile(row)" size="14" />
                      <Database v-else size="14" />
                    </template>
                    {{ canReindexFile(row) ? '重新入库' : getFilePrimaryAction(row)?.label || '入库' }}
                  </a-button>

                  <a-button
                    v-if="canManageMilvus"
                    type="text"
                    block
                    :disabled="!canReparseDocument(row)"
                    @click="handleReparseDocument(row)"
                  >
                    <template #icon><RotateCw size="14" aria-hidden="true" /></template>
                    重新解析
                  </a-button>

                  <a-button
                    v-if="!readonly"
                    type="text"
                    block
                    danger
                    @click="handleDeleteFile(row)"
                    :disabled="!canUseFileMutations || !canDeleteFile(row)"
                  >
                    <template #icon><Trash2 size="14" /></template>
                    {{ isFilteredView ? '请到文件所在目录删除' : '删除文件' }}
                  </a-button>
                </template>
              </div>
            </template>
            <a-button type="text" :icon="h(Ellipsis)" class="action-trigger-btn" />
          </a-popover>
        </div>
      </template>
    </FileBrowserTable>
  </div>
</template>

<script setup>
import { ref, computed, h, onBeforeUnmount, watch } from 'vue'
import { useKnowledgeBaseStore } from '@/modules/knowledge/model/knowledgeBase'
import { useBackgroundJobsStore } from '@/modules/background-jobs'
import OCRSelector from '@/modules/settings/ui/OCRSelector.vue'
import { message } from 'ant-design-vue'
import { documentApi, graphBuildApi } from '@/apis/knowledge_api'
import { fileFailureReason } from '../model/fileSummary'
import { confirmFileDeletion } from './confirmFileDeletion'
import {
  FILE_ACTIONS,
  FILE_STATUS_FILTER_OPTIONS,
  canDeleteFile,
  canDownloadFile,
  canIndexFile,
  canOpenFileDetail,
  canParseFile,
  canReindexFile,
  canSelectFile,
  getBatchIndexButtonLabel,
  getFilePrimaryAction,
  getFileStatusLabel,
  getFileStatusView,
  isIndexedStatus,
  isStableDocument,
  isTerminalFileFailure
} from '@/modules/knowledge/model/knowledge_file_policy'
import { normalizeDocumentSort } from '@/modules/knowledge/model/document_list_params'
import {
  canDragKnowledgeFile,
  canDropKnowledgeFileIntoFolder,
  canMutateKnowledgeFiles
} from '@/modules/knowledge/model/knowledgeFileMutations'
import {
  Trash2,
  Download,
  RotateCw,
  ListRestart,
  Ellipsis,
  FolderPlus,
  CheckSquare,
  FileText,
  Database,
  Filter,
  MoreHorizontal,
  Network,
  Eraser,
  Pencil,
  Search,
  CircleCheck as CheckCircleFilled,
  Hourglass as HourglassFilled,
  CircleX as CloseCircleFilled,
  Clock as ClockCircleFilled,
  FileText as FileTextFilled
} from '@lucide/vue'

const store = useKnowledgeBaseStore()
const jobsStore = useBackgroundJobsStore()

const emit = defineEmits(['search', 'view-graph'])

const props = defineProps({
  readonly: { type: Boolean, default: false }
})

const readonly = computed(() => props.readonly)

const applyFilters = async (overrides = {}) => {
  const nextStatus = overrides.status ?? statusFilter.value
  const recursive = nextStatus !== 'all'
  const currentFolder = folderBreadcrumbs.value[folderBreadcrumbs.value.length - 1]
  const parentId = currentFolder?.file_id || null
  // 选中项只对应当前页文件；换筛选后旧 id 已不在文件表里。
  selectedRowKeys.value = []
  await store.loadDocumentFiles({
    page: 1,
    parentId: recursive ? null : parentId,
    status: nextStatus,
    recursive
  })
}

const handleStatusMenuClick = async (e) => {
  statusFilter.value = e.key
  await applyFilters({ status: e.key })
}

const statusIconMap = {
  success: CheckCircleFilled,
  progress: HourglassFilled,
  error: CloseCircleFilled,
  clock: ClockCircleFilled,
  file: FileTextFilled
}

const getStatusText = (status) => getFileStatusView(status).label

const getStatusTone = (status) => getFileStatusView(status).tone

const getStatusIcon = (status) => {
  const icon = getFileStatusView(status).icon
  return statusIconMap[icon] || null
}

const hasStatusAction = (record) => {
  return Boolean(getFilePrimaryAction(record))
}

const getStatusActionTitle = (record) => {
  const action = getFilePrimaryAction(record)
  if (action) return action.label
  return getStatusText(record.status)
}

const files = computed(() => store.documentFiles || [])
const folderBreadcrumbs = computed(() => store.folderBreadcrumbs || [])
const fileBreadcrumbItems = computed(() =>
  folderBreadcrumbs.value.map((item, index) => ({
    ...item,
    key: item.file_id || `root-${index}`,
    name: item.filename || '全部文件',
    dropDisabled: false
  }))
)
const isFilteredView = computed(() => Boolean(store.fileBrowser.recursive))
const manualRefreshPending = ref(false)
const refreshing = computed(() => manualRefreshPending.value || store.state.knowledgeBaseLoading || store.fileBrowser.loading)
const lock = computed(() => store.state.lock || store.state.batchDeleting || store.fileBrowser.loading || Boolean(store.fileBrowser.error))
const batchDeleting = computed(() => store.state.batchDeleting)
const chunkLoading = computed(() => store.state.chunkLoading)
const selectedRowKeys = computed({
  get: () => store.selectedRowKeys,
  set: (keys) => (store.selectedRowKeys = keys)
})

const isSelectionMode = ref(false)
const overflowMenuOpen = ref(false)

const currentStatusLabel = computed(() => {
  if (statusFilter.value === 'all') return ''
  const opt = statusOptions.find((o) => o.value === statusFilter.value)
  return opt ? opt.label : getStatusText(statusFilter.value)
})

// 只从当前页取可选文件，保留用户勾选的顺序。锁定时保留选择，禁用操作。
const selectableFiles = computed(() =>
  new Map(files.value.filter((file) => canSelectFile(file)).map((file) => [file.file_id, file]))
)
const selectedFiles = computed(() =>
  selectedRowKeys.value.map((id) => selectableFiles.value.get(id)).filter(Boolean)
)
const selectedParseIds = computed(() =>
  selectedFiles.value.filter(canParseFile).map((file) => file.file_id)
)
const selectedIndexIds = computed(() =>
  selectedFiles.value.filter(canIndexFile).map((file) => file.file_id)
)
const canBatchParse = computed(() => !lock.value && selectedParseIds.value.length > 0)
const canBatchIndex = computed(() => !lock.value && selectedIndexIds.value.length > 0)
const canBatchDelete = computed(() =>
  canUseFileMutations.value && selectedFiles.value.length > 0 &&
  selectedFiles.value.length === selectedRowKeys.value.length && selectedFiles.value.every(file => canDeleteFile(file))
)
const batchIndexButtonLabel = computed(() => getBatchIndexButtonLabel(selectedFiles.value))
const isAllSelected = computed(() =>
  selectedFiles.value.length > 0 && selectedFiles.value.length === selectableFiles.value.size
)
const isPartiallySelected = computed(() => selectedFiles.value.length > 0 && !isAllSelected.value)

const onSelectAllChange = (e) => {
  if (lock.value) return
  selectedRowKeys.value = e.target.checked ? [...selectableFiles.value.keys()] : []
}

const failurePopoverVisibleMap = ref({})
/** 键盘正在读取正文时，鼠标离开标签不能关闭浮层。 */
function setFailureDetailOpen(fileId, open) {
  const content = document.getElementById(`file-failure-content-${fileId}`)
  if (!open && content?.contains(document.activeElement)) return
  failurePopoverVisibleMap.value[fileId] = open
}

/** 将标签后的 Tab 顺序接到传送到页面末尾的错误正文。 */
function focusFailureReason(event, fileId) {
  if (event.shiftKey || !failurePopoverVisibleMap.value[fileId]) return
  const reason = document.getElementById(`file-failure-reason-${fileId}`)
  if (reason) {
    event.preventDefault()
    reason.focus()
  }
}

/** 键盘离开错误详情时收起浮层，不改变下一控件的焦点。 */
function leaveFailureDetail(event, fileId) {
  const trigger = document.getElementById(`file-failure-trigger-${fileId}`)
  if (!event.currentTarget.contains(event.relatedTarget) && event.relatedTarget !== trigger) {
    failurePopoverVisibleMap.value[fileId] = false
  }
}

/** 关闭错误浮层并归还焦点，方便继续用键盘浏览文件。 */
function closeFailureDetail(fileId) {
  failurePopoverVisibleMap.value[fileId] = false
  document.getElementById(`file-failure-trigger-${fileId}`)?.focus()
}

const popoverVisibleMap = ref({})
const closePopover = (fileId) => {
  if (fileId) {
    popoverVisibleMap.value[fileId] = false
  }
}

/** 从单个文件进入其图谱。 */
const viewFileGraph = (row) => {
  closePopover(row.file_id)
  emit('view-graph', row)
}

const fileGraphClearTarget = ref(null)
const clearingGraphFileId = computed(() => {
  const target = fileGraphClearTarget.value
  return target?.submitting ? target.row.file_id : null
})
const processing = ref(null)
const configTarget = computed(() => (processing.value?.params ? processing.value : null))
const isIndexConfig = computed(() => configTarget.value?.action === FILE_ACTIONS.INDEX)
const configLoading = computed(() => chunkLoading.value || Boolean(configTarget.value?.submitting))
const documentReparseSubmitting = computed(() =>
  configTarget.value?.kind === 'reparse' && Boolean(configTarget.value.submitting)
)
const canManageMilvus = computed(() => !readonly.value && store.knowledgeBase.kb_type?.toLowerCase() === 'milvus')
const canModifyContent = computed(() =>
  canManageMilvus.value && !lock.value && !documentReparseSubmitting.value && !clearingGraphFileId.value
)

const canModifyStableFile = (row) => canModifyContent.value && isStableDocument(row)

/** 尚无解析正文的文件也可以从空稿开始编辑。 */
const editFileMarkdown = (row) => {
  if (!canModifyStableFile(row)) return
  closePopover(row.file_id)
  store.openFileDetail(row.file_id, { edit: true })
}

/** 有原件的稳定文件可重新解析，失败后仍保留恢复入口。 */
const canReparseDocument = (row) => canModifyStableFile(row) && row.has_original_file === true

/** 重新解析成功后才会替换旧版。配置框需要区分首次解析和重新解析。 */
const handleReparseDocument = (row) => {
  if (canReparseDocument(row)) {
    return openFileConfig(row, FILE_ACTIONS.PARSE, `重新解析：${row.filename}`, 'reparse')
  }
}

/** 后台任务终态回读列表和统计，提交成功不代替持久状态。 */
const submitReparseDocument = async ({ row, isCurrent }, params) => {
  const registerJob = jobsStore.createJobRegistration(() => {
    if (isCurrent()) void store.refreshFilesAndInfo()
  })
  const data = await documentApi.reparseDocument(store.kbId, row.file_id, params)
  if (data.job_id) registerJob({ job_id: data.job_id })
  if (!isCurrent()) return false
  message.success(data.message || '重新解析任务已提交，完成后请重新入库并重建全库图谱')
  await store.refreshFilesAndInfo()
  return true
}

/** 仅允许清除已有分块的稳定文件，后端最终执行权限与并发检查。 */
const canClearFileGraph = (row) =>
  canModifyContent.value && canIndexFile(row) && (row.has_active_chunks ?? Number(row.chunk_count) > 0)

/** 展示清除范围，并绑定确认时所属的知识库。 */
const handleClearFileGraph = (row) => {
  if (!canClearFileGraph(row)) return
  closePopover(row.file_id)
  fileGraphClearTarget.value = { row, isCurrent: store.captureKnowledgeBaseVisit() }
}

/** 提交后台清除任务，失败保留确认内容以便重试。 */
const submitClearFileGraph = async () => {
  const target = fileGraphClearTarget.value
  if (!target?.isCurrent() || !canClearFileGraph(target.row)) return
  target.submitting = true
  const registerJob = jobsStore.createJobRegistration()
  try {
    const data = await graphBuildApi.clearFile(store.kbId, target.row.file_id)
    if (data.job_id) registerJob({ job_id: data.job_id })
    if (target !== fileGraphClearTarget.value || !target.isCurrent()) return
    message.success(data.message || '图谱清除任务已提交，可在后台任务中查看进度')
    fileGraphClearTarget.value = null
  } catch (error) {
    if (target === fileGraphClearTarget.value && target.isCurrent()) {
      message.error(error.message || '提交图谱清除任务失败')
    }
  } finally {
    target.submitting = false
  }
}

const folderDialog = ref(null)

const showCreateFolderModal = (parentId = store.fileBrowser.parentId) => {
  if (readonly.value || lock.value) return
  if (parentId) closePopover(parentId)
  folderDialog.value = { parentId, name: '', isCurrent: store.captureKnowledgeBaseVisit() }
}

const showRenameFolderModal = (record) => {
  if (!canUseFileMutations.value) return
  closePopover(record.file_id)
  folderDialog.value = {
    renameId: record.file_id,
    name: record.filename || '',
    isCurrent: store.captureKnowledgeBaseVisit()
  }
}

/** 保存前重新检查目标，旧弹窗的请求不能关闭新弹窗或刷新另一个知识库。 */
const saveFolder = async () => {
  const target = folderDialog.value
  if (!target || target.saving || !target.isCurrent() || readonly.value || lock.value) return
  if (target.renameId && !canUseFileMutations.value) return
  const name = target.name.trim()
  if (!name) {
    message.warning('请输入文件夹名称')
    return
  }

  target.saving = true
  const action = target.renameId ? '重命名' : '创建'
  try {
    if (target.renameId) await documentApi.renameFolder(store.kbId, target.renameId, name)
    else await documentApi.createFolder(store.kbId, target.name, target.parentId)
    if (!target.isCurrent()) return
    if (folderDialog.value === target) folderDialog.value = null
    message.success(`${action}成功`)
    await store.refreshFilesAndInfo()
  } catch (error) {
    if (target.isCurrent() && folderDialog.value === target) {
      message.error(`${action}失败 ${error.message || '未知错误'}`)
    }
  } finally {
    target.saving = false
  }
}

defineExpose({
  showCreateFolderModal,
  applyStatusFilter: async (status) => {
    statusFilter.value = status
    await applyFilters({ status })
  },
  startPendingIndex: (count) => startPending(FILE_ACTIONS.INDEX, count),
  startPendingParse: (count) => startPending(FILE_ACTIONS.PARSE, count)
})

const openFolder = async (record) => {
  statusFilter.value = 'all'
  await store.enterFolder(record)
}

const toggleSelectionMode = () => {
  isSelectionMode.value = !isSelectionMode.value
  if (!isSelectionMode.value) {
    selectedRowKeys.value = []
  }
}

const draggedRecord = ref(null)
const dragOverFolderId = ref(null)

const canUseFileMutations = computed(() =>
  canMutateKnowledgeFiles({
    readonly: readonly.value,
    locked: lock.value,
    filtered: isFilteredView.value
  })
)

const canDragRow = (record) =>
  canDragKnowledgeFile({
    enabled: canUseFileMutations.value,
    record,
    breadcrumbs: fileBreadcrumbItems.value,
    files: files.value
  })

const canDropInto = (target) => canDropKnowledgeFileIntoFolder(draggedRecord.value, target)

const resetDragState = () => {
  draggedRecord.value = null
  dragOverFolderId.value = null
}

const handleDragStart = (event, record) => {
  if (!canDragRow(record)) {
    event.preventDefault()
    return
  }
  draggedRecord.value = record
  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('text/plain', record.file_id)
}

const handleDragOver = (event, target) => {
  if (!canDropInto(target)) return
  event.preventDefault()
  event.dataTransfer.dropEffect = 'move'
  dragOverFolderId.value = target.file_id
}

const handleDragLeave = (event, target) => {
  if (event.currentTarget.contains(event.relatedTarget)) return
  if (dragOverFolderId.value === target.file_id) dragOverFolderId.value = null
}

const moveDocument = async (record, targetFolderId) => {
  if (!canUseFileMutations.value || !record) return
  const isCurrent = store.captureKnowledgeBaseVisit()
  try {
    await documentApi.moveDocument(store.kbId, record.file_id, targetFolderId)
    if (!isCurrent()) return
    message.success(`已将“${record.filename}”移动到目标文件夹`)
    await store.refreshFilesAndInfo()
  } catch (error) {
    console.error(error)
    if (isCurrent()) message.error('移动失败: ' + (error.message || '未知错误'))
  }
}

const handleDrop = async (event, target) => {
  if (!canDropInto(target)) return
  event.preventDefault()
  const record = draggedRecord.value
  resetDragState()
  await moveDocument(record, target.file_id)
}

const handleBreadcrumbDrop = async ({ item }) => {
  if (!draggedRecord.value || item.dropDisabled) return
  const record = draggedRecord.value
  resetDragState()
  await moveDocument(record, item.file_id || null)
}

/** 参数加载和弹窗共用一个目标，后一次操作使前一次的读取与提交回执失效。 */
const selectProcessingTarget = (action, options) => {
  processing.value = {
    action,
    ...options,
    isCurrent: store.captureKnowledgeBaseVisit(),
    params: options.row ? null : processingParams(action)
  }
  return processing.value
}

const isCurrentTarget = (target) => target === processing.value && target.isCurrent()

const closeConfig = () => {
  processing.value = null
}

watch(
  [
    readonly,
    () => processing.value?.isCurrent() ?? true,
    () => folderDialog.value?.isCurrent() ?? true,
    () => fileGraphClearTarget.value?.isCurrent() ?? true,
    () => store.fileDetailFileId,
    () => store.fileBrowser.parentId,
    () => store.fileBrowser.page,
    () => store.fileBrowser.pageSize,
    () => store.fileBrowser.status,
    () => store.fileBrowser.sortBy,
    () => store.fileBrowser.sortOrder
  ],
  () => {
    closeConfig()
    folderDialog.value = null
    fileGraphClearTarget.value = null
    resetDragState()
  },
  { flush: 'sync' }
)
onBeforeUnmount(() => {
  closeConfig()
  store.closeDeletionConfirmation(store.pendingDeletion)
})

const processingParams = (action, params) => {
  if (action === FILE_ACTIONS.PARSE) return { ocr_engine: params?.ocr_engine || '' }
  const config = params?.chunk_parser_config
  return {
    chunk_preset_id: params?.chunk_preset_id || '',
    chunk_parser_config: isPlainObject(config) ? { ...config } : {}
  }
}

/** 文件保存的 OCR 引擎和用户的选择都优先于默认值。 */
const handleOcrOptionsLoaded = (data) => {
  const target = configTarget.value
  if (target?.action === FILE_ACTIONS.PARSE && !target.ocrTouched) {
    target.params.ocr_engine = data?.default_engine || ''
  }
}

const pageSizeOptions = ['100', '300', '500']

// 表格分页配置
const tablePagination = computed(() => ({
  current: store.fileBrowser.page,
  pageSize: store.fileBrowser.pageSize,
  total: store.fileBrowser.total,
  showSizeChanger: true,
  showTotal: (total) => `共 ${total} 项`,
  pageSizeOptions,
  hideOnSinglePage: true
}))

// 选中项只对应当前页；翻页或改排序后旧 id 不再对应这批文件。
const handleBrowserTableChange = ({ pagination, sorter, extra }) => {
  if (extra?.action === 'sort') {
    const nextSort = normalizeDocumentSort(sorter)
    selectedRowKeys.value = []
    store.loadDocumentFiles({
      page: 1,
      pageSize: pagination?.pageSize,
      sortBy: nextSort.sortBy,
      sortOrder: nextSort.sortOrder
    })
    return
  }
  if (extra?.action !== 'paginate') return
  selectedRowKeys.value = []
  store.loadDocumentFiles({
    page: pagination?.current,
    pageSize: pagination?.pageSize
  })
}

const statusFilter = ref('all')
const statusOptions = FILE_STATUS_FILTER_OPTIONS

const sortOrderFor = (key) =>
  store.fileBrowser.sortBy === key ? store.fileBrowser.sortOrder || null : null

// 排序交给服务端。sorter 不能是比较函数，否则 ant-design-vue 只排当前页。
const columnsCompact = computed(() => [
  {
    title: '文件名',
    dataIndex: 'filename',
    key: 'filename',
    ellipsis: true,
    width: 280,
    sorter: true,
    sortOrder: sortOrderFor('filename'),
    sortDirections: ['ascend', 'descend']
  },
  {
    title: '内容量',
    dataIndex: 'content_amount',
    key: 'content_amount',
    width: 110,
    sorter: true,
    sortOrder: sortOrderFor('content_amount'),
    sortDirections: ['ascend', 'descend']
  },
  {
    title: '创建人',
    dataIndex: 'created_by',
    key: 'created_by',
    width: 130
  },
  {
    title: '状态',
    dataIndex: 'status',
    key: 'status',
    width: 104,
    sorter: true,
    sortOrder: sortOrderFor('status'),
    sortDirections: ['ascend', 'descend']
  },
  {
    title: '时间',
    dataIndex: 'created_at',
    key: 'created_at',
    width: 180,
    sorter: true,
    sortOrder: sortOrderFor('created_at'),
    sortDirections: ['ascend', 'descend']
  },
  { title: '操作', key: 'action', dataIndex: 'file_id', width: 64, align: 'center' }
])

const handleRefresh = async () => {
  if (refreshing.value) return
  manualRefreshPending.value = true
  try {
    await store.refreshFilesAndInfo()
  } finally {
    manualRefreshPending.value = false
  }
}

const handleBreadcrumbClick = async (index) => {
  statusFilter.value = 'all'
  await store.goToFolder(index)
}

const handleBreadcrumbPayloadClick = async ({ index }) => {
  await handleBreadcrumbClick(index)
}

const handleOpenRow = (record) => {
  if (record.is_folder) {
    openFolder(record)
    return
  }
  openFileDetail(record)
}

const onSelectChange = (keys) => {
  if (!lock.value) selectedRowKeys.value = keys.filter((key) => selectableFiles.value.has(key))
}

const getCheckboxProps = (record) => ({
  disabled: !canSelectFile(record, lock.value)
})

const tableSelection = computed(() => {
  if (readonly.value || !isSelectionMode.value) return null
  return {
    selectedRowKeys: selectedRowKeys.value,
    onChange: onSelectChange,
    getCheckboxProps
  }
})

// 每次确认绑定打开时的目标。关闭旧弹窗不能取消新的确认。
watch(
  () => store.pendingDeletion,
  (request, _, onCleanup) => {
    if (!request) return
    const dialog = confirmFileDeletion({
      breadcrumbs: folderBreadcrumbs.value,
      targets: request.targets,
      batch: request.batch,
      afterClose: () => store.closeDeletionConfirmation(request),
      onOk: () => store.submitDeletion(request)
    })
    onCleanup(() => dialog.destroy())
  },
  { flush: 'sync' }
)

const handleDeleteFile = (record) => {
  if (!canUseFileMutations.value) return
  closePopover(record.file_id)
  store.requestFileDeletion(record)
}

const handleBatchDelete = () => {
  if (!canBatchDelete.value) return
  store.requestBatchDeletion()
}

const openBatchConfig = (action, ids, label) => {
  if (readonly.value || lock.value || configLoading.value) return
  if (!ids.length) {
    message.warning(`没有可${label}的文件`)
    return
  }
  selectProcessingTarget(action, { kind: 'batch', ids: [...ids], title: `批量${label}参数配置` })
}

const handleBatchParse = () => openBatchConfig(FILE_ACTIONS.PARSE, selectedParseIds.value, '解析')
const handleBatchIndex = () => openBatchConfig(FILE_ACTIONS.INDEX, selectedIndexIds.value, '入库')

const startPending = (action, count) => {
  if (readonly.value || configLoading.value) return false
  if (lock.value) {
    message.warning('当前有文件处理中，请稍后再试')
    return false
  }

  const label = action === FILE_ACTIONS.PARSE ? '解析' : '入库'
  const total = Number(count || 0)
  if (total <= 0) {
    message.info(`没有待${label}文档`)
    return false
  }

  selectProcessingTarget(action, { kind: 'pending', total, title: `待${label}文件参数配置` })
  return true
}

const openFileDetail = (record) => {
  if (!canOpenFileDetail(record)) {
    message.error(
      isTerminalFileFailure(record)
        ? '文件处理失败，请查看状态中的失败原因'
        : '文件未处理完成，请稍后再试'
    )
    return
  }
  store.openFileDetail(record.file_id)
}

const handleDownloadFile = async (record) => {
  closePopover(record.file_id)
  const kbId = store.kbId
  if (!kbId) {
    console.error('无法获取知识库ID，知识库ID:', store.kbId, '记录:', record)
    message.error('无法获取知识库ID，请刷新页面后重试')
    return
  }

  try {
    const response = await documentApi.downloadDocument(kbId, record.file_id)
    await downloadResponse(response, record.filename)
  } catch (error) {
    console.error('下载文件时出错:', error)
    const errorMessage = error.message || '下载失败，请稍后重试'
    message.error(errorMessage)
  }
}

const handleParseFile = (record) => {
  if (!canParseFile(record)) return
  const title = record.status === 'error_parsing' ? '重试解析参数配置' : '解析参数配置'
  return openFileConfig(record, FILE_ACTIONS.PARSE, title)
}

const handleIndexFile = (record) => {
  if (!canIndexFile(record)) return
  const title = canReindexFile(record) ? '重新入库参数配置' : '入库参数配置'
  return openFileConfig(record, FILE_ACTIONS.INDEX, title)
}

const handleStatusAction = async (record) => {
  if (lock.value || !hasStatusAction(record)) return

  const action = getFilePrimaryAction(record)
  if (action?.type === FILE_ACTIONS.PARSE) {
    await handleParseFile(record)
    return
  }

  if (action?.type === FILE_ACTIONS.INDEX) {
    await handleIndexFile(record)
  }
}

const openFileConfig = async (row, action, title, kind = 'single') => {
  if (readonly.value || lock.value || configLoading.value) return
  closePopover(row.file_id)
  const target = selectProcessingTarget(action, { kind, title, row, ids: [row.file_id] })
  try {
    const params = row.processing_params ||
      (await documentApi.getDocumentInfo(store.kbId, row.file_id))?.meta?.processing_params
    if (!isCurrentTarget(target)) return
    target.ocrTouched = Boolean(params?.ocr_engine)
    target.params = processingParams(action, params)
  } catch (error) {
    if (!isCurrentTarget(target)) return
    closeConfig()
    message.error(error.message || '加载文件处理参数失败')
  }
}

const handleConfigConfirm = async () => {
  const target = configTarget.value
  if (!target || !target.isCurrent() || readonly.value || lock.value || configLoading.value) return
  const { kind, ids, params } = target
  if (kind === 'reparse' && !canReparseDocument(target.row)) return
  if (!isIndexConfig.value && !params.ocr_engine) {
    message.error('OCR 引擎选项尚未加载，请稍后重试')
    return
  }

  target.submitting = true
  try {
    let result
    if (isIndexConfig.value) {
      const payload = buildChunkParamsPayload(params)
      result = kind === 'pending'
        ? await store.indexPendingFiles(payload)
        : await store.indexFiles(ids, payload)
    } else {
      const payload = { ocr_engine: params.ocr_engine }
      if (kind === 'reparse') result = await submitReparseDocument(target, payload)
      else if (kind === 'pending') result = await store.parsePendingFiles(payload)
      else result = await store.parseFiles(ids, payload)
    }
    if (!result || !isCurrentTarget(target)) return
    if (kind === 'batch' || kind === 'pending') selectedRowKeys.value = []
    closeConfig()
  } catch (error) {
    if (isCurrentTarget(target)) message.error(error.message || '提交文件处理任务失败')
  } finally {
    target.submitting = false
  }
}

watch(
  () => store.kbId,
  async (nextKbId) => {
    if (!nextKbId) return
    statusFilter.value = 'all'
    await store.loadDocumentFiles({ kbId: nextKbId, page: 1 })
  },
  { immediate: true }
)

const formatFileTableTime = (value) => {
  const parsed = parseToShanghai(value)
  if (!parsed) return '-'

  const oneYearAgo = parseToShanghai(Date.now()).subtract(1, 'year')
  if (parsed.isAfter(oneYearAgo)) {
    return parsed.format('MM月DD日 HH:mm:ss')
  }

  return parsed.format('YYYY年MM月DD日')
}

const formatContentCount = (value) => {
  const number = Number(value || 0)
  const absValue = Math.abs(number)
  if (absValue >= 1_000_000) return `${(number / 1_000_000).toFixed(1)}m`
  if (absValue >= 1_000) return `${(number / 1_000).toFixed(1)}k`
  return number.toLocaleString('zh-CN')
}

const formatTokenAmount = (file) => `${formatContentCount(file?.token_count)} Tokens`

const formatChunkAmount = (file) => `${formatContentCount(file?.chunk_count)} Chunks`

// 导入工具函数
import { parseToShanghai } from '@/shared/lib/time'
import { buildChunkParamsPayload, isPlainObject } from '@/modules/knowledge/model/chunkUtils'
import { downloadResponse } from '@/shared/lib/file_utils'
import ChunkParamsConfig from '@/modules/knowledge/ui/ChunkParamsConfig.vue'
import FileBrowserTable from '@/shared/ui/FileBrowserTable.vue'
import FileTypeIcon from '@/shared/ui/FileTypeIcon.vue'
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'
</script>

<style scoped lang="less">
.file-failure-content {
  width: min(360px, calc(100vw - 48px));
}
.file-failure-heading {
  display: block;
  margin-bottom: 8px;
  color: var(--color-text);
  font-size: 13px;
  font-weight: 600;
}
.file-error-message {
  max-height: 240px;
  overflow: auto;
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: inherit;
  font-size: 12px;
  line-height: 1.7;
  color: var(--color-text-secondary);
  user-select: text;
  &:focus-visible {
    outline: 2px solid var(--main-color);
    outline-offset: 2px;
  }
}
.file-failure-retry {
  margin-top: 8px;
  padding: 0;
}

.file-table-container {
  display: flex;
  flex-grow: 1;
  flex-direction: column;
  max-height: 100%;
  background: var(--gray-0);
  overflow: hidden;
  border-radius: 12px;
  border: 1px solid var(--gray-150);
  container-type: inline-size;
  container-name: file-table;
}

.knowledge-file-browser {
  flex: 1 1 auto;
  min-height: 0;
}

.file-table-search-button {
  font-size: 12px;
}

.file-breadcrumb-filter {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
  gap: 6px;
  margin-left: 12px;
  padding: 0 8px;
  border-radius: 4px;
  background: var(--main-10);
  color: var(--main-color);
  font-size: 12px;
  line-height: 24px;
  white-space: nowrap;
}

.panel-actions {
  display: flex;
  align-items: center;
  gap: 8px;

  .panel-actions-default {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .overflow-trigger {
    display: none;
  }
}

@container file-table (max-width: 480px) {
  .panel-actions {
    .panel-actions-default {
      display: none;
    }

    .overflow-trigger {
      display: flex;
    }
  }
}

.batch-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 12px;
  background-color: var(--main-10);
  border-radius: 4px;
  margin-bottom: 4px;
  flex-shrink: 0;
}

.batch-info {
  display: flex;
  align-items: center;
  gap: 8px;
}

.batch-info span {
  font-size: 12px;
  font-weight: 500;
  color: var(--gray-700);
}

.batch-actions .ant-btn {
  font-size: 12px;
  padding: 4px 8px;
  height: auto;
  border-radius: 4px;
  display: flex;
  align-items: center;
  gap: 4px;

  svg {
    width: 14px;
    height: 14px;
  }
}

.index-pending-alert {
  margin-bottom: 12px;
}

.parse-params {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.parse-pending-alert {
  margin-bottom: 4px;
}

.setting-item {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.setting-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--gray-700);
}

.param-description {
  font-size: 12px;
  color: var(--gray-400);
  margin: 4px 0 0 0;
  line-height: 1.4;
}

.file-name-cell,
.folder-row,
.main-btn {
  align-items: center;
  min-width: 0;
  max-width: 100%;
}

.file-name-cell {
  display: inline-flex;
  vertical-align: middle;
  width: auto;
  border-radius: 4px;
  transition:
    background-color 0.12s ease,
    box-shadow 0.12s ease,
    opacity 0.12s ease;

  &[draggable='true'] {
    cursor: grab;
  }

  &.is-dragging {
    opacity: 0.45;
  }

  &.is-drop-target {
    background: var(--main-10);
    box-shadow: 0 0 0 2px var(--main-200);
  }
}

.main-btn {
  display: inline-flex;
  justify-content: flex-start;
  padding: 0;
  height: auto;
  line-height: 1.4;
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text);
  text-decoration: none;
}

.folder-row {
  display: inline-flex;
}

.file-name-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.main-btn:hover {
  cursor: pointer;
  color: var(--main-color);
}

.table-row-actions {
  display: flex;
}

.table-row-actions button {
  display: flex;
  align-items: center;
}

.table-row-actions button svg {
  width: 16px;
  height: 16px;
}

.file-status-cell {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  color: var(--gray-700);
  white-space: nowrap;
}

.published-index {
  color: var(--gray-700);
  font-size: 12px;
  line-height: 16px;
}

.file-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  box-sizing: border-box;
  min-height: 24px;
  max-width: 100%;
  padding: 0 8px;
  border: 1px solid transparent;
  border-radius: 999px;
  background: var(--gray-50);
  color: var(--gray-700);
  font-family: inherit;
  font-size: 12px;
  line-height: 1;
  white-space: nowrap;
  appearance: none;
}

.file-status-action {
  cursor: pointer;
}

.file-status-action:hover:not(:disabled) {
  background: var(--gray-100);
  border-color: var(--gray-200);
  color: var(--gray-900);
}

.file-status-action:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.file-status-icon {
  display: inline-flex;
  align-items: center;
}

.file-status-pill:focus-visible {
  outline: 2px solid var(--main-color);
  outline-offset: 2px;
}
.file-status-failure,
.file-status-pill.status-error {
  background: var(--color-error-50);
  color: var(--color-error-700);
}
.file-status-failure {
  cursor: help;
}
.file-status-pill.status-success {
  background: var(--color-success-50);
  color: var(--color-success-700);
}
.file-status-pill.status-info {
  background: var(--color-info-50);
  color: var(--color-info-700);
}
.file-status-pill.status-warning {
  background: var(--color-warning-50);
  color: var(--color-warning-900);
}
.file-status-pill.status-primary {
  background: var(--main-10);
  color: var(--main-color);
}

.file-time-cell {
  color: var(--gray-600);
  white-space: nowrap;
}

.file-content-amount {
  color: var(--gray-600);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.file-creator {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: 100%;
  min-width: 0;
  vertical-align: middle;
}

.file-creator-name {
  min-width: 0;
  overflow: hidden;
  color: var(--gray-700);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.file-creator-empty {
  color: var(--gray-400);
}

.panel-action-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 6px;
  padding: 4px;
  color: var(--gray-600);
  background-color: var(--gray-0);
  box-shadow: 0 0 0 1px var(--shadow-1);
  transition: all 0.1s ease;
  font-size: 12px;
  width: auto;
  height: auto;

  &.expand {
    transform: scaleX(-1);
  }

  &.expanded {
    transform: scaleX(1);
  }
}

.panel-action-btn.auto-refresh-btn.ant-btn-primary {
  background-color: var(--main-color);
  border-color: var(--main-color);
  color: var(--gray-0);
}

.panel-action-btn:hover {
  background-color: var(--gray-50);
  color: var(--main-color);
  /* border: 1px solid var(--main-100); */
}

.panel-action-btn.active {
  color: var(--main-color);
  background-color: var(--main-10);
  font-weight: 600;
  box-shadow: 0 0 0 1px var(--main-200);
}

.action-trigger-btn {
  padding: 0;
  width: 24px;
  height: 24px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 4px;
  color: var(--gray-500);
  transition: all 0.2s;

  &:hover {
    background-color: var(--gray-100);
    color: var(--main-color);
  }

  svg {
    width: 16px;
    height: 16px;
  }
}

.folder-row {
  cursor: pointer;

  &:hover {
    color: var(--main-color);
  }
}
</style>

<style lang="less">
.file-action-popover {
  .ant-popover-inner {
    padding: 4px;
  }

  .ant-popover-inner {
    border-radius: 8px;
    border: 1px solid var(--gray-150);
    box-shadow: 0 4px 12px var(--shadow-2);
    overflow: hidden;
  }

  .ant-popover-arrow {
    display: none;
  }
}

.file-action-list {
  display: flex;
  flex-direction: column;
  gap: 0;

  .ant-btn {
    text-align: left;
    height: 30px;
    font-size: 14px;
    display: flex;
    align-items: center;
    justify-content: flex-start;
    border-radius: 6px;
    padding: 0 8px;
    border: none;
    box-shadow: none;

    &:hover {
      background-color: var(--gray-50);
      color: var(--main-color);
    }

    &.ant-btn-dangerous:hover {
      background-color: var(--color-error-50);
      color: var(--color-error-500);
    }

    span {
      font-size: 13px;
    }
  }

  .ant-btn:disabled {
    background-color: transparent;
    color: var(--gray-300);
    cursor: not-allowed;
  }
}

.panel-overflow-popover {
  .ant-popover-inner {
    padding: 0;
    border-radius: 8px;
    border: 1px solid var(--gray-150);
    background: var(--gray-0);
    box-shadow: 0 4px 16px var(--shadow-3);
    overflow: hidden;
  }

  .ant-popover-arrow {
    display: none;
  }
}

.overflow-menu-panel {
  width: 160px;
  background: var(--gray-0);
  border: 1px solid var(--gray-150);
  border-radius: 8px;

  .overflow-actions {
    display: flex;
    flex-direction: column;
    padding: 4px;
  }

  .overflow-action-item {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 12px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 13px;
    color: var(--gray-700);
    transition: background-color 0.1s ease;

    &:hover {
      background-color: var(--gray-50);
      color: var(--main-color);
    }

    &.active {
      color: var(--main-color);
      background-color: var(--main-10);
      font-weight: 500;
    }

    .overflow-action-hint {
      margin-left: auto;
      font-size: 12px;
      color: var(--gray-400);
    }

    .spin {
      animation: spin 1s linear infinite;
    }
  }
}

@keyframes spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
