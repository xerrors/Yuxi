import { defineStore } from 'pinia'
import { computed, ref, reactive, shallowRef, watch } from 'vue'
import { message } from 'ant-design-vue'
import { knowledgeBaseApi, documentApi } from '@/apis/knowledge_api'
import { useBackgroundJobsStore } from '@/modules/background-jobs'
import { useUserStore } from '@/modules/identity'
import { copyTextToClipboard } from '@/shared/lib/clipboard'
import { compareCreatedAtDesc } from '@/shared/lib/time'
import { canDeleteFile, deletionTarget, isProcessingFile, matchesDeletionTarget } from './knowledge_file_policy'
import { buildDocumentListParams } from '@/modules/knowledge/model/document_list_params'

/** 目录和详情页共用复制结果，浏览器拒绝写入时提示失败。 */
export async function copyKnowledgeBaseId(kbId) {
  if (!kbId) {
    message.warning('知识库 ID 为空')
    return
  }
  try {
    await copyTextToClipboard(kbId)
    message.success('知识库 ID 已复制')
  } catch {
    message.error('复制失败')
  }
}

// 自动轮询参数：链式调度（等上一轮请求全部返回后再排下一轮），处理中文件长时间无进展时按 2 倍退避并最终自动停止；
// 基础间隔与后端文件统计缓存节奏（10s）对齐，避免高频请求重复全表聚合
const AUTO_REFRESH_POLL_INTERVAL_MS = 10000
const AUTO_REFRESH_MAX_INTERVAL_MS = 30000
const AUTO_REFRESH_STALE_POLLS_LIMIT = 6
// 提交解析/入库后、worker 领取前的宽限轮数：文件仍保持提交前状态，处理计数为 0，
// 若立即停止轮询，列表会停在"等待领取"直到用户手动刷新。宽限有界，僵尸状态不会无限轮询。
const AUTO_REFRESH_SUBMISSION_GRACE_POLLS = 12
const SUBMISSION_WAITING_STATUSES = new Set(['uploaded', 'parsed', 'error_parsing', 'error_indexing', 'failed'])

/** 仅在存在等待领取的文件且宽限未耗尽时继续轮询。 */
export function consumeSubmissionGrace({ hasWaitingFiles, gracePolls }) {
  if (!hasWaitingFiles || gracePolls <= 0) return { continuePolling: false, gracePolls }
  return { continuePolling: true, gracePolls: gracePolls - 1 }
}

function createFileBrowser() {
  return {
    loading: false,
    error: '',
    parentId: null,
    page: 1,
    pageSize: 100,
    total: 0,
    status: 'all',
    recursive: false,
    sortBy: null,
    sortOrder: null
  }
}

export const useKnowledgeBaseStore = defineStore('knowledgeBase', () => {
  const jobsStore = useBackgroundJobsStore()
  const userStore = useUserStore()

  // State
  const knowledgeBases = ref([])
  const knowledgeBase = ref({})
  const kbId = ref(null)
  const fileDetailFileId = ref(null)
  const documentFiles = ref([])
  const filesOnPage = computed(() => new Map(documentFiles.value.map(file => [file.file_id, file])))
  const folderBreadcrumbs = ref([{ file_id: null, filename: '全部文件' }])

  const selectedRowKeys = ref([])
  const fileBrowser = reactive(createFileBrowser())

  const state = reactive({
    listLoading: false,
    creating: false,
    knowledgeBaseLoading: false,
    lock: false,
    fileDetailModalVisible: false,
    markdownEditRequested: false,
    batchDeleting: false,
    chunkLoading: false,
    autoRefresh: false
  })

  // 自动轮询状态：refreshTimer 保存链式调度的定时器；refreshGeneration 用于废弃过期轮询轮次
  let refreshTimer = null
  let refreshGeneration = 0
  let refreshStablePolls = 0
  let refreshIntervalMs = AUTO_REFRESH_POLL_INTERVAL_MS
  let refreshSubmissionGracePolls = 0
  let refreshLastProcessingCount = null
  const visitId = ref(0)
  let infoRequestId = 0
  let fileRequestId = 0
  let fileSnapshotRevision = 0
  const pendingDeletion = shallowRef(null)

  /** 只关闭对应的确认框，已经提交的删除仍按回执处理。 */
  function closeDeletionConfirmation(request) {
    if (request === pendingDeletion.value) pendingDeletion.value = null
  }

  function setCurrentFiles(items) {
    fileSnapshotRevision++
    documentFiles.value = items
    knowledgeBase.value = {
      ...knowledgeBase.value,
      files: Object.fromEntries(items.map((item) => [item.file_id, item]))
    }
  }

  function clearFilePage() {
    pendingDeletion.value = null
    setCurrentFiles([])
    selectedRowKeys.value = []
    fileBrowser.total = 0
  }

  function resetFileBrowser() {
    fileRequestId++
    setCurrentFiles([])
    folderBreadcrumbs.value = [{ file_id: null, filename: '全部文件' }]
    Object.assign(fileBrowser, createFileBrowser())
  }

  let listRequest = null
  watch(
    () => userStore.accessIdentity,
    () => {
      clearKnowledgeBase()
      listRequest = null
      knowledgeBases.value = []
      state.listLoading = false
    },
    { flush: 'sync' }
  )

  /** 同一身份的布局和列表共用在途读取。增删后重新请求，旧响应不能覆盖新目录。 */
  function loadKnowledgeBases({ refresh = false } = {}) {
    if (listRequest && !refresh) return listRequest
    const read = userStore.isAdmin
      ? knowledgeBaseApi.getKnowledgeBases()
      : knowledgeBaseApi.getAccessibleKnowledgeBases(refresh ? undefined : userStore.accessIdentity)
    const request = read
      .then((data) => {
        if (listRequest === request) {
          knowledgeBases.value = [...(data?.knowledge_bases || [])].sort(compareCreatedAtDesc)
        }
      })
      .catch((error) => {
        if (listRequest !== request) return
        if (error.message?.includes('权限')) message.error('没有权限访问知识库')
        throw error
      })
      .finally(() => {
        if (listRequest !== request) return
        listRequest = null
        state.listLoading = false
      })
    listRequest = request
    state.listLoading = true
    return request
  }

  async function createKnowledgeBase(formData) {
    // 验证
    if (!formData.name?.trim()) {
      message.error('知识库名称不能为空')
      return false
    }

    if (!formData.kb_type) {
      message.error('请选择知识库类型')
      return false
    }

    state.creating = true
    try {
      const data = await knowledgeBaseApi.createKnowledgeBase(formData)
      message.success('创建成功')
      await loadKnowledgeBases({ refresh: true })
      return data
    } catch (error) {
      console.error('创建知识库失败:', error)
      message.error(error.message || '创建失败')
      throw error
    } finally {
      state.creating = false
    }
  }

  /** 文件任务需要跨越弹窗确认和异步请求，同库重开也算一次新访问。 */
  function captureKnowledgeBaseVisit() {
    const revision = visitId.value
    const id = kbId.value
    return () => revision === visitId.value && id === kbId.value
  }

  function invalidateFileOperations() {
    pendingDeletion.value = null
    visitId.value++
    state.chunkLoading = false
    state.batchDeleting = false
    state.lock = state.knowledgeBaseLoading
    state.markdownEditRequested = false
    selectedRowKeys.value = []
  }

  // 权限撤回后即使很快恢复，已打开的确认框和排队的下一批也不能复用。
  watch(
    () => knowledgeBase.value.can_manage,
    (allowed, previous) => {
      if (previous === true && allowed !== true && knowledgeBase.value.kb_id) invalidateFileOperations()
    },
    { flush: 'sync' }
  )

  function clearKnowledgeBase() {
    infoRequestId++
    stopAutoRefresh()
    refreshSubmissionGracePolls = 0
    state.knowledgeBaseLoading = false
    invalidateFileOperations()
    knowledgeBase.value = {}
    closeFileDetail()
    resetFileBrowser()
  }

  /** 离开详情页即结束这次访问，已被后端接受的作业仍由后台任务列表跟踪。 */
  function closeKnowledgeBase() {
    clearKnowledgeBase()
    kbId.value = null
  }

  /** 再次打开同一知识库也要重新确认访问范围。普通刷新保留已加载的文件分页。 */
  function openKnowledgeBase(id) {
    clearKnowledgeBase()
    kbId.value = id
    return getKnowledgeBaseInfo(id)
  }

  async function getKnowledgeBaseInfo(id, isBackground = false) {
    const kbIdValue = id || kbId.value
    if (!kbIdValue || kbIdValue !== kbId.value) return false
    const requestId = ++infoRequestId
    const isCurrent = () => requestId === infoRequestId && kbIdValue === kbId.value
    const filesRevision = fileSnapshotRevision

    if (!isBackground) {
      state.lock = true
      state.knowledgeBaseLoading = true
    }
    try {
      const data = await knowledgeBaseApi.getKnowledgeBaseInfo(kbIdValue)
      if (!isCurrent()) return false
      const currentFiles = knowledgeBase.value.files || {}
      // 文件分页快照更新后，较早的元信息不能覆盖它的文件与统计。
      const current = knowledgeBase.value
      const keepFileSnapshot = filesRevision !== fileSnapshotRevision
      knowledgeBase.value = {
        ...data,
        files: keepFileSnapshot ? currentFiles : data?.files || currentFiles,
        ...(keepFileSnapshot ? { stats: current.stats, row_count: current.row_count } : {})
      }
      // 元信息响应可能不含 files；只据此开启，不能当作"无活动"停止或消耗宽限。
      ensureAutoRefreshForProcessing(knowledgeBase.value.files, knowledgeBase.value.stats, Boolean(data?.files))
      return true
    } catch (error) {
      if (!isCurrent()) return false
      console.error(error)
      message.error(error.message || '获取知识库信息失败')
      return false
    } finally {
      if (requestId === infoRequestId) {
        if (state.knowledgeBaseLoading) state.lock = false
        state.knowledgeBaseLoading = false
      }
    }
  }

  async function updateKnowledgeBaseInfo(id, formData) {
    if (id !== kbId.value) return
    const isCurrent = captureKnowledgeBaseVisit()
    try {
      state.lock = true
      await knowledgeBaseApi.updateKnowledgeBase(id, formData)
      if (!isCurrent()) return
      message.success('知识库信息更新成功')
      await getKnowledgeBaseInfo(id)
    } catch (error) {
      if (!isCurrent()) return
      console.error(error)
      message.error(error.message || '更新失败')
    } finally {
      if (isCurrent()) state.lock = false
    }
  }

  function matchesDeletion(targets) {
    const { parentId, recursive } = fileBrowser
    if (recursive || folderBreadcrumbs.value.at(-1)?.file_id !== parentId) return false
    return targets.every(target => matchesDeletionTarget(filesOnPage.value.get(target.file_id), target, parentId))
  }

  function canSubmitDeletion(targets) {
    if (state.lock || state.batchDeleting || fileBrowser.loading || fileBrowser.error) return false
    return knowledgeBase.value.can_manage !== false && matchesDeletion(targets)
  }

  /** 单项删除允许选择文件或文件夹。 */
  function requestFileDeletion(record) {
    if (!record) return
    const targets = [deletionTarget(record)]
    if (canSubmitDeletion(targets)) pendingDeletion.value = { targets, batch: false }
  }

  /** 只确认当前页选中的文件，不能批量删除文件夹。 */
  function requestBatchDeletion() {
    const files = selectedRowKeys.value.map(id => filesOnPage.value.get(id))
    if (!files.length || !files.every(file => canDeleteFile(file))) return
    const targets = files.map(deletionTarget)
    if (canSubmitDeletion(targets)) pendingDeletion.value = { targets, batch: true }
  }

  function applyFileStats(stats) {
    fileSnapshotRevision++
    knowledgeBase.value = { ...knowledgeBase.value, stats, row_count: stats.row_count }
  }

  /** 列表可能已刷新或翻页，只扣减当前页仍显示的条目。 */
  function removeDeletedRows(targets) {
    const removed = new Set(targets.map(target => target.file_id))
    const remaining = documentFiles.value.filter(file => !removed.has(file.file_id))
    const removedCount = documentFiles.value.length - remaining.length
    if (!removedCount) return
    setCurrentFiles(remaining)
    selectedRowKeys.value = selectedRowKeys.value.filter(id => !removed.has(id))
    fileBrowser.total = Math.max(0, fileBrowser.total - removedCount)
  }

  // 改排序、翻页和跨目录筛选后，当前列表仍可能包含删除目标。
  function canListDeletionTarget(target) {
    return fileBrowser.recursive || fileBrowser.parentId === target.parent_id
  }

  /** 批量删除只含同目录文件。删除单个文件夹时，用户可能已经进入它的子目录。 */
  async function refreshAfterDeletion(targets, stats) {
    const [target] = targets
    const deletedFolderIndex = target.is_folder
      ? folderBreadcrumbs.value.findIndex(folder => folder.file_id === target.file_id)
      : -1
    if (deletedFolderIndex > 0) {
      if (!fileBrowser.recursive) {
        closeFileDetail()
        return goToFolder(deletedFolderIndex - 1)
      }
      // 跨目录筛选继续生效，退出筛选时回到仍存在的父目录。
      folderBreadcrumbs.value = folderBreadcrumbs.value.slice(0, deletedFolderIndex)
    } else if (targets.some(item => item.file_id === fileDetailFileId.value)) {
      closeFileDetail()
    }

    if (!canListDeletionTarget(target)) {
      if (stats) ensureAutoRefreshForProcessing(documentFiles.value, stats)
      return
    }
    removeDeletedRows(targets)
    const lastPage = Math.max(1, Math.ceil(fileBrowser.total / fileBrowser.pageSize))
    await loadDocumentFiles({
      page: fileBrowser.loading ? fileBrowser.page : Math.min(fileBrowser.page, lastPage),
      isBackground: true,
      includeStats: !stats
    })
  }

  /** 确认只能用一次。提交后，回执归本次知识库访问，关闭弹窗不撤销请求。 */
  async function submitDeletion(request) {
    if (!request || pendingDeletion.value !== request || request.submitted) return
    const { targets, batch } = request
    if (!canSubmitDeletion(targets)) {
      closeDeletionConfirmation(request)
      message.warning('文件列表已变化，请重新确认')
      return
    }

    request.submitted = true
    const isCurrent = captureKnowledgeBaseVisit()
    if (batch) state.batchDeleting = true
    else state.lock = true
    try {
      const result = await documentApi.deleteSelection(kbId.value, { targets })
      if (!isCurrent()) return
      if (result.stats) applyFileStats(result.stats)
      message.success(batch ? `成功删除 ${result.deleted_count} 个文件` : '删除成功')
      await refreshAfterDeletion(targets, result.stats)
    } catch (error) {
      if (!isCurrent()) return
      if (error.status === 409) message.warning(error.message || '文件已变化，请重新确认')
      else message.error(error.message || '删除结果未确认，请刷新后核对')
      if (canListDeletionTarget(targets[0])) await loadDocumentFiles({ isBackground: true, reset: true })
    } finally {
      if (isCurrent()) {
        if (batch) state.batchDeleting = false
        else state.lock = false
      }
    }
  }

  function ensureAutoRefreshForProcessing(filesMap, stats = null, hasFileSignal = true) {
    if (Number(stats?.processing_count || 0) > 0) {
      startAutoRefresh()
      return
    }

    const files = Array.isArray(filesMap) ? filesMap : Object.values(filesMap || {})
    if (files.some(isProcessingFile)) {
      startAutoRefresh()
      return
    }
    if (!hasFileSignal || !state.autoRefresh) return

    // worker 尚未领取已提交的文件时，继续轮询到宽限耗尽。
    const grace = consumeSubmissionGrace({
      hasWaitingFiles: files.some((file) => SUBMISSION_WAITING_STATUSES.has(file.status)),
      gracePolls: refreshSubmissionGracePolls
    })
    refreshSubmissionGracePolls = grace.gracePolls
    if (!grace.continuePolling) stopAutoRefresh()
  }

  async function loadDocumentFiles(options = {}) {
    const kbIdValue = options.kbId || kbId.value
    if (!kbIdValue || kbIdValue !== kbId.value) return
    const requestId = ++fileRequestId
    const isCurrent = () => requestId === fileRequestId && kbIdValue === kbId.value

    const nextStatus = options.status ?? fileBrowser.status
    const nextRecursive = options.recursive ?? nextStatus !== 'all'
    const nextParentId = nextRecursive
      ? null
      : options.parentId === null
        ? null
        : (options.parentId ?? fileBrowser.parentId)
    const nextPage = Number(options.page ?? fileBrowser.page) || 1
    const nextPageSize = Number(options.pageSize ?? fileBrowser.pageSize) || 100
    const nextSortBy = options.sortBy !== undefined ? options.sortBy || null : fileBrowser.sortBy || null
    const nextSortOrder =
      options.sortOrder !== undefined ? options.sortOrder || null : fileBrowser.sortOrder || null
    const contextChanged =
      fileBrowser.parentId !== nextParentId ||
      fileBrowser.page !== nextPage ||
      fileBrowser.pageSize !== nextPageSize ||
      fileBrowser.status !== nextStatus ||
      fileBrowser.recursive !== nextRecursive ||
      (fileBrowser.sortBy || null) !== nextSortBy ||
      (fileBrowser.sortOrder || null) !== nextSortOrder
    if (contextChanged || options.reset) {
      // 面包屑和分页切到目标位置时，旧列表、勾选项及删除确认同时失效。
      clearFilePage()
      fileBrowser.error = ''
    }

    Object.assign(fileBrowser, {
      parentId: nextParentId,
      page: nextPage,
      pageSize: nextPageSize,
      status: nextStatus,
      recursive: nextRecursive,
      sortBy: nextSortBy,
      sortOrder: nextSortOrder
    })

    if (!options.isBackground) {
      fileBrowser.loading = true
    }

    const filesRevision = fileSnapshotRevision
    try {
      const params = buildDocumentListParams({
        page: nextPage,
        pageSize: nextPageSize,
        status: nextStatus,
        recursive: nextRecursive,
        parentId: nextParentId,
        sortBy: nextSortBy,
        sortOrder: nextSortOrder
      })

      if (options.includeStats === false) params.include_stats = false
      const data = await documentApi.listDocuments(kbIdValue, params)
      if (!isCurrent()) return

      // 新目录的行仍然有效，随请求返回的统计可能早于删除回执。
      const keepStats = options.includeStats === false || filesRevision !== fileSnapshotRevision
      const items = data?.items || []
      fileBrowser.error = ''
      setCurrentFiles(items)
      const deletion = pendingDeletion.value
      if (deletion && !deletion.submitted && !matchesDeletion(deletion.targets)) closeDeletionConfirmation(deletion)
      Object.assign(fileBrowser, {
        parentId: nextParentId,
        page: data?.page || nextPage,
        pageSize: data?.page_size || nextPageSize,
        total: data?.total || 0,
        status: nextStatus,
        recursive: nextRecursive
      })

      if (!keepStats && data?.stats) applyFileStats(data.stats)
      ensureAutoRefreshForProcessing(items, keepStats ? knowledgeBase.value.stats : data?.stats)
      return true
    } catch (error) {
      if (!isCurrent()) return
      console.error(error)
      clearFilePage()
      fileBrowser.error = '文件列表加载失败，请刷新重试'
      if (!options.isBackground) {
        message.error(error.message || '加载文件列表失败')
      }
    } finally {
      if (requestId === fileRequestId) fileBrowser.loading = false
    }
  }

  async function enterFolder(folder) {
    if (!folder?.is_folder || folderBreadcrumbs.value.at(-1)?.file_id === folder.file_id) return
    // 连点两个同级目录时，第二次点击仍来自原列表，不能接到第一个目录下面。
    const parent = folder.parent_id === undefined
      ? folderBreadcrumbs.value.length - 1
      : folderBreadcrumbs.value.findIndex(item => item.file_id === folder.parent_id)
    if (parent < 0) return
    folderBreadcrumbs.value = [
      ...folderBreadcrumbs.value.slice(0, parent + 1),
      {
        file_id: folder.file_id,
        filename: folder.filename,
        parent_id: folderBreadcrumbs.value[parent].file_id
      }
    ]
    selectedRowKeys.value = []
    await loadDocumentFiles({
      parentId: folder.file_id,
      page: 1,
      status: 'all',
      recursive: false
    })
  }

  async function goToFolder(index) {
    const nextBreadcrumbs = folderBreadcrumbs.value.slice(0, index + 1)
    const target = nextBreadcrumbs[nextBreadcrumbs.length - 1]
    folderBreadcrumbs.value = nextBreadcrumbs
    selectedRowKeys.value = []
    await loadDocumentFiles({
      parentId: target?.file_id || null,
      page: 1,
      status: 'all',
      recursive: false
    })
  }

  async function addFiles({ items, contentType, params, parentId }) {
    if (!items.length) {
      message.error(contentType === 'file' ? '请先上传文件' : '请输入有效的网页链接')
      return
    }
    const requestParams = { ...params, content_type: contentType }
    if (parentId) requestParams.parent_id = parentId
    return submitFileJob(
      () => documentApi.addDocuments(kbId.value, items, requestParams),
      `${contentType === 'file' ? '文件' : 'URL'}已提交处理，请查看文件列表中的状态`,
      { upload: true }
    )
  }

  async function parseFiles(fileIds, params = {}) {
    if (fileIds.length === 0) return
    return submitFileJob(
      () => documentApi.parseDocuments(kbId.value, fileIds, params),
      '解析任务已提交'
    )
  }

  async function parsePendingFiles(params = {}) {
    return submitFileJob(
      () => documentApi.parsePendingDocuments(kbId.value, params),
      '解析任务已提交'
    )
  }

  async function indexFiles(fileIds, params = {}) {
    if (fileIds.length === 0) return
    return submitFileJob(
      () => documentApi.indexDocuments(kbId.value, fileIds, params),
      '入库任务已提交'
    )
  }

  async function indexPendingFiles(params = {}) {
    return submitFileJob(
      () => documentApi.indexPendingDocuments(kbId.value, params),
      '入库任务已提交'
    )
  }

  /** 上传、解析和入库共用作业回执。离开页面后仍登记同一身份的作业，但不刷新新页面。 */
  async function submitFileJob(submit, successMessage, { upload = false } = {}) {
    const isCurrent = captureKnowledgeBaseVisit()
    const identity = userStore.accessIdentity
    const registerJob = jobsStore.createJobRegistration(() => {
      if (isCurrent()) void refreshFilesAndInfo()
    })
    state.chunkLoading = true
    try {
      const data = await submit()
      if (data.status !== 'success' && data.status !== 'queued') {
        if (isCurrent()) message.error(data.message || (upload ? '处理失败' : '提交失败'))
        return false
      }
      if (data.job_id && identity === userStore.accessIdentity) registerJob({ job_id: data.job_id })
      if (!isCurrent()) return true
      if (!upload) refreshSubmissionGracePolls = AUTO_REFRESH_SUBMISSION_GRACE_POLLS
      startAutoRefresh()
      if (upload && data.failed) message.warning(data.message)
      else message.success(data.message || successMessage)

      // 留出 worker 领取作业的时间。等待期间切库不能发起新库的第二次读取。
      await new Promise((resolve) => setTimeout(resolve, 1000))
      if (isCurrent()) await refreshFilesAndInfo()
      return true
    } catch (error) {
      if (isCurrent()) message.error(error.message || (upload ? '处理请求失败' : '请求失败'))
      return false
    } finally {
      if (isCurrent()) state.chunkLoading = false
    }
  }

  /** 详情组件可能还在加载，每次打开都重新指定阅读或编辑，不能继承上次点击。 */
  function openFileDetail(fileId, { edit = false } = {}) {
    const nextFileId = typeof fileId === 'object' ? fileId?.file_id : fileId
    if (!nextFileId) {
      message.error('文件信息不完整')
      return
    }
    fileDetailFileId.value = nextFileId
    state.markdownEditRequested = edit
    state.fileDetailModalVisible = true
  }

  function closeFileDetail() {
    state.fileDetailModalVisible = false
    state.markdownEditRequested = false
    fileDetailFileId.value = null
  }

  // 链式调度：等上一轮请求全部返回后再排下一轮，避免慢接口下请求堆积重叠
  function scheduleAutoRefresh() {
    refreshTimer = setTimeout(runAutoRefreshTick, refreshIntervalMs)
  }

  async function runAutoRefreshTick() {
    const generation = refreshGeneration
    const gracePollsBeforeTick = refreshSubmissionGracePolls
    refreshTimer = null
    if (!state.autoRefresh) return

    await refreshFilesAndInfo()

    // 期间被重新 start/stop，本轮的退避结论作废
    if (generation !== refreshGeneration) return
    if (!state.autoRefresh) return

    // 处理中文件数量持续不变则按 2 倍退避，达到上限仍无进展即自动停止（覆盖僵尸状态）
    const processingCount = Number(knowledgeBase.value?.stats?.processing_count || 0)
    if (processingCount === refreshLastProcessingCount) {
      refreshStablePolls += 1
      refreshIntervalMs = Math.min(refreshIntervalMs * 2, AUTO_REFRESH_MAX_INTERVAL_MS)
    } else {
      refreshStablePolls = 0
      refreshIntervalMs = AUTO_REFRESH_POLL_INTERVAL_MS
    }
    refreshLastProcessingCount = processingCount

    if (
      refreshStablePolls >= AUTO_REFRESH_STALE_POLLS_LIMIT &&
      documentFiles.value.some((file) => SUBMISSION_WAITING_STATUSES.has(file.status)) &&
      refreshSubmissionGracePolls > 0
    ) {
      // 正常回读已扣减；列表失败时仍消耗预算，避免旧快照无限续轮。
      if (refreshSubmissionGracePolls === gracePollsBeforeTick) refreshSubmissionGracePolls -= 1
      scheduleAutoRefresh()
      return
    }

    if (refreshStablePolls >= AUTO_REFRESH_STALE_POLLS_LIMIT) {
      stopAutoRefresh()
      return
    }
    scheduleAutoRefresh()
  }

  function startAutoRefresh() {
    if (state.autoRefresh) return
    state.autoRefresh = true
    refreshGeneration += 1
    refreshStablePolls = 0
    refreshIntervalMs = AUTO_REFRESH_POLL_INTERVAL_MS
    refreshLastProcessingCount = Number(knowledgeBase.value?.stats?.processing_count || 0)
    scheduleAutoRefresh()
  }

  function stopAutoRefresh() {
    state.autoRefresh = false
    refreshGeneration += 1
    if (refreshTimer) {
      clearTimeout(refreshTimer)
      refreshTimer = null
    }
  }

  /** 文件和统计独立请求，旧元信息不能回退较新的文件快照。 */
  function refreshFilesAndInfo() {
    return Promise.all([
      getKnowledgeBaseInfo(undefined, true),
      loadDocumentFiles({ isBackground: true })
    ])
  }

  /** 命中缺少能力字段时只查所属库，目录未加载时保留未知的读取能力。 */
  function getDocumentCapabilities(item) {
    const kb =
      knowledgeBases.value.find((kb) => kb.kb_id === item.kb_id) ||
      (knowledgeBase.value?.kb_id === item.kb_id ? knowledgeBase.value : null)
    return {
      supports_document_read: item.supports_document_read ?? kb?.supports_document_read,
      supports_documents: item.supports_documents ?? kb?.supports_documents ?? false
    }
  }

  function getKnowledgeBaseNameById(id) {
    const normalizedId = String(id || '').trim()
    if (!normalizedId) return ''

    const matchedKnowledgeBase = knowledgeBases.value.find(
      (item) => String(item.kb_id || '').trim() === normalizedId
    )
    if (matchedKnowledgeBase?.name) return matchedKnowledgeBase.name

    if (String(knowledgeBase.value?.kb_id || '').trim() === normalizedId) {
      return knowledgeBase.value?.name || ''
    }

    return ''
  }

  return {
    knowledgeBases,
    knowledgeBase,
    kbId,
    fileDetailFileId,
    documentFiles,
    folderBreadcrumbs,
    selectedRowKeys,
    fileBrowser,
    state,
    loadKnowledgeBases,
    createKnowledgeBase,
    captureKnowledgeBaseVisit,
    openKnowledgeBase,
    closeKnowledgeBase,
    getKnowledgeBaseInfo,
    updateKnowledgeBaseInfo,
    pendingDeletion,
    requestFileDeletion,
    requestBatchDeletion,
    submitDeletion,
    closeDeletionConfirmation,
    addFiles,
    parseFiles,
    parsePendingFiles,
    indexFiles,
    indexPendingFiles,
    openFileDetail,
    closeFileDetail,
    loadDocumentFiles,
    enterFolder,
    goToFolder,
    refreshFilesAndInfo,

    stopAutoRefresh,
    getDocumentCapabilities,
    getKnowledgeBaseNameById
  }
})
