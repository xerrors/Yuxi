import { defineStore } from 'pinia'
import { ref, reactive, watch } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { knowledgeBaseApi, documentApi } from '@/apis/knowledge_api'
import { useBackgroundJobsStore } from '@/modules/background-jobs'
import { useUserStore } from '@/modules/identity'
import { copyTextToClipboard } from '@/shared/lib/clipboard'
import { compareCreatedAtDesc } from '@/shared/lib/time'
import { canSelectFile, isProcessingFile } from '@/modules/knowledge/model/knowledge_file_policy'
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
  let fileBrowserContextId = 0
  const visitId = ref(0)
  let infoRequestId = 0
  let fileRequestId = 0
  let fileSnapshotRevision = 0

  function setCurrentFileMap(items = []) {
    knowledgeBase.value = {
      ...knowledgeBase.value,
      files: Object.fromEntries(items.map((item) => [item.file_id, item]))
    }
  }

  function resetFileBrowser() {
    fileBrowserContextId += 1
    documentFiles.value = []
    folderBreadcrumbs.value = [{ file_id: null, filename: '全部文件' }]
    Object.assign(fileBrowser, createFileBrowser())
    setCurrentFileMap([])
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

  /** 文件和目录共用确认及刷新逻辑。确认期间切库就作废旧操作。 */
  function handleDeleteFile(record) {
    const isCurrent = captureKnowledgeBaseVisit()
    const { file_id, is_folder, filename } = record
    Modal.confirm({
      title: is_folder ? '删除文件夹' : '删除文件',
      content: is_folder
        ? `确定要删除文件夹 "${filename}" 及其包含的所有内容吗？`
        : '确定要删除该文件吗？',
      okText: '确认',
      cancelText: '取消',
      onOk: async () => {
        if (!isCurrent()) return
        state.lock = true
        try {
          await documentApi.deleteDocument(kbId.value, file_id)
          if (!isCurrent()) return
          await refreshFilesAndInfo()
          if (is_folder && isCurrent()) message.success('删除成功')
        } catch (error) {
          if (!isCurrent()) return
          message.error(error.message || '删除失败')
          throw error
        } finally {
          if (isCurrent()) state.lock = false
        }
      }
    })
  }

  function handleBatchDelete() {
    const files = knowledgeBase.value.files || {}
    const validFileIds = selectedRowKeys.value.filter((fileId) => {
      const file = files[fileId]
      return canSelectFile(file)
    })

    if (validFileIds.length === 0) {
      message.info('没有可删除的文件')
      return
    }

    const isCurrent = captureKnowledgeBaseVisit()
    Modal.confirm({
      title: '批量删除文件',
      content: `确定要删除选中的 ${validFileIds.length} 个文件吗？`,
      okText: '确认',
      cancelText: '取消',
      onOk: async () => {
        if (!isCurrent()) return
        state.batchDeleting = true
        let successCount = 0
        let failureCount = 0
        const totalCount = validFileIds.length
        const progressKey = `batch-delete-${Date.now()}`
        message.loading({ content: `正在删除文件 0/${totalCount}`, key: progressKey, duration: 0 })

        try {
          const CHUNK_SIZE = 50
          for (let i = 0; i < totalCount; i += CHUNK_SIZE) {
            const chunk = validFileIds.slice(i, i + CHUNK_SIZE)

            try {
              const res = await documentApi.batchDeleteDocuments(kbId.value, chunk)
              successCount += res.deleted_count || 0
              failureCount += res.failed_items?.length || 0
            } catch (err) {
              if (!isCurrent()) return
              console.error(`删除批次 ${i / CHUNK_SIZE + 1} 失败`, err)
              failureCount += chunk.length
            }
            if (!isCurrent()) return
            message.loading({
              content: `正在删除文件 ${i + chunk.length}/${totalCount}`,
              key: progressKey,
              duration: 0
            })
          }

          if (successCount > 0 && failureCount === 0) {
            message.success(`成功删除 ${successCount} 个文件`)
          } else if (successCount > 0 && failureCount > 0) {
            message.warning(`成功删除 ${successCount} 个文件，${failureCount} 个文件删除失败`)
          } else if (failureCount > 0) {
            message.error(`${failureCount} 个文件删除失败`)
          }

          selectedRowKeys.value = []
          await refreshFilesAndInfo()
        } catch (error) {
          if (isCurrent()) message.error(error.message || '批量删除过程中发生错误')
        } finally {
          message.destroy(progressKey)
          if (isCurrent()) state.batchDeleting = false
        }
      }
    })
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
    const token = userStore.token
    if (!kbIdValue) return
    const requestId = ++fileRequestId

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
    if (contextChanged) fileBrowserContextId += 1
    const contextId = fileBrowserContextId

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

      const data = await documentApi.listDocuments(kbIdValue, params)
      if (
        requestId !== fileRequestId ||
        contextId !== fileBrowserContextId ||
        kbIdValue !== kbId.value ||
        token !== userStore.token
      )
        return

      const items = data?.items || []
      fileSnapshotRevision += 1
      documentFiles.value = items
      setCurrentFileMap(items)
      Object.assign(fileBrowser, {
        parentId: nextParentId,
        page: data?.page || nextPage,
        pageSize: data?.page_size || nextPageSize,
        total: data?.total || 0,
        status: nextStatus,
        recursive: nextRecursive
      })

      if (data?.stats) {
        knowledgeBase.value = {
          ...knowledgeBase.value,
          stats: data.stats,
          row_count: data.stats.row_count
        }
      }
      ensureAutoRefreshForProcessing(items, data?.stats)
    } catch (error) {
      if (contextId !== fileBrowserContextId || requestId !== fileRequestId) return
      console.error(error)
      if (!options.isBackground) {
        message.error(error.message || '加载文件列表失败')
      }
    } finally {
      if (contextId === fileBrowserContextId && requestId === fileRequestId) {
        fileBrowser.loading = false
      }
    }
  }

  async function enterFolder(folder) {
    if (!folder?.is_folder || folderBreadcrumbs.value.at(-1)?.file_id === folder.file_id) return
    folderBreadcrumbs.value = [
      ...folderBreadcrumbs.value,
      {
        file_id: folder.file_id,
        filename: folder.filename,
        parent_id: folder.file_id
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
    handleDeleteFile,
    handleBatchDelete,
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
