export const FILE_ACTIONS = {
  PARSE: 'parse',
  INDEX: 'index'
}

const STATUS_VIEW = {
  uploaded: { label: '待解析', tone: 'status-warning', icon: 'clock' },
  parsing: { label: '解析中', tone: 'status-info', icon: 'progress' },
  parsed: { label: '待入库', tone: 'status-primary', icon: 'file' },
  error_parsing: { label: '解析失败', tone: 'status-error', icon: 'error' },
  indexing: { label: '入库中', tone: 'status-info', icon: 'progress' },
  indexed: { label: '已入库', tone: 'status-success', icon: 'success' },
  error_indexing: { label: '入库失败', tone: 'status-error', icon: 'error' },
  done: { label: '已入库', tone: 'status-success', icon: 'success' },
  failed: { label: '入库失败', tone: 'status-error', icon: 'error' },
  processing: { label: '处理中', tone: 'status-info', icon: 'progress' },
  waiting: { label: '等待中', tone: 'status-warning', icon: 'clock' }
}

const STATUS_ACTION = {
  uploaded: { type: FILE_ACTIONS.PARSE, label: '解析文件' },
  error_parsing: { type: FILE_ACTIONS.PARSE, label: '重试解析' },
  parsed: { type: FILE_ACTIONS.INDEX, label: '入库' },
  error_indexing: { type: FILE_ACTIONS.INDEX, label: '重试入库' },
  failed: { type: FILE_ACTIONS.INDEX, label: '重试入库' }
}

const PARSED_PREVIEW_STATUSES = new Set(['done', 'parsed', 'indexed', 'error_indexing'])
const SOURCE_ONLY_PREVIEW_STATUSES = new Set(['uploaded', 'error_parsing'])
const TABLE_SELECTION_BLOCKED_STATUSES = new Set(['processing', 'waiting'])
const STABLE_STATUSES = new Set([
  'uploaded', 'parsed', 'done', 'indexed', 'error_parsing', 'error_indexing', 'failed'
])
const PROCESSING_STATUSES = new Set(['processing', 'waiting', 'parsing', 'indexing'])
const INDEXABLE_STATUSES = new Set(['parsed', 'error_indexing', 'failed', 'done', 'indexed'])
const PARSEABLE_STATUSES = new Set(['uploaded', 'error_parsing'])
const DOWNLOADABLE_STATUSES = new Set(['done', 'indexed', 'parsed', 'error_indexing', 'failed'])

export const FILE_STATUS_FILTER_OPTIONS = [
  { label: '待解析', value: 'uploaded' },
  { label: '解析中', value: 'parsing' },
  { label: '待入库', value: 'parsed' },
  { label: '解析失败', value: 'error_parsing' },
  { label: '入库中', value: 'indexing' },
  { label: '已入库', value: 'indexed' },
  { label: '等待中', value: 'waiting' },
  { label: '处理中', value: 'processing' },
  { label: '入库失败', value: 'error_indexing' }
]

export const getFileStatusView = (status) =>
  STATUS_VIEW[status] || { label: status || '', tone: '', icon: null }

/** 同一次入库失败，有旧分块时显示“重建失败”。筛选项仍用原状态名。 */
export function getFileStatusLabel(record) {
  if (record.has_active_chunks && record.status === 'indexing') return '重建中'
  if (record.has_active_chunks && isIndexFailure(record.status)) return '重建失败'
  return getFileStatusView(record.status).label
}

export const getFilePrimaryAction = (record) => {
  if (!record || record.is_folder) return null
  return STATUS_ACTION[record.status] || null
}

export const canParseFile = (record) =>
  Boolean(record && !record.is_folder && PARSEABLE_STATUSES.has(record.status))

export const canIndexFile = (record) =>
  Boolean(record && !record.is_folder && INDEXABLE_STATUSES.has(record.status))

export const canReindexFile = (record) =>
  Boolean(record && !record.is_folder && isIndexedStatus(record.status))

/** 选中项里只要有首次入库，批量按钮就保持“批量入库”。 */
export const getBatchIndexButtonLabel = (records) => {
  const indexable = (records || []).filter((record) => canIndexFile(record))
  if (indexable.length > 0 && indexable.every((record) => canReindexFile(record))) {
    return '批量重新入库'
  }
  return '批量入库'
}

export const canDownloadFile = (record) =>
  Boolean(
    record &&
    !record.is_folder &&
    record.file_type !== 'url' &&
    DOWNLOADABLE_STATUSES.has(record.status)
  )

export const canSelectFile = (record, locked = false) =>
  Boolean(
    record && !record.is_folder && !locked && !TABLE_SELECTION_BLOCKED_STATUSES.has(record.status)
  )

export const canDeleteFile = (record, locked = false) =>
  Boolean(record && !record.is_folder && !locked && !PROCESSING_STATUSES.has(record.status))

/** 编辑正文和重新解析只接受已知的稳定状态。权限与原件要求由各入口判断。 */
export const isStableDocument = (record) =>
  Boolean(record && !record.is_folder && STABLE_STATUSES.has(record.status))

export const isProcessingFile = (record) =>
  Boolean(record && PROCESSING_STATUSES.has(record.status))

/** 固定确认框展示的文件身份、名称、类型和所在目录。 */
export function deletionTarget({ file_id, filename, parent_id, is_folder }) {
  return { file_id, filename, parent_id: parent_id ?? null, is_folder: Boolean(is_folder) }
}

/** 列表刷新和提交时都核对当前行，避免文件移动或开始处理后沿用旧确认。 */
export function matchesDeletionTarget(row, target, parentId) {
  if (!row || isProcessingFile(row)) return false
  return row.file_id === target.file_id &&
    row.filename === target.filename && Boolean(row.is_folder) === target.is_folder &&
    target.parent_id === parentId && (row.parent_id ?? null) === parentId
}

export const isTerminalFileFailure = (record) =>
  Boolean(record && !record.is_folder && (record.status === 'error_parsing' || isIndexFailure(record.status)))

export const canOpenFileDetail = (record) =>
  canPreviewParsed(record) ||
  canPreviewChunks(record) ||
  Boolean(record && SOURCE_ONLY_PREVIEW_STATUSES.has(record.status) && canPreviewOriginal(record))

export const getDefaultDetailView = (record) => {
  if (canPreviewParsed(record)) return 'markdown'
  if (canPreviewOriginal(record)) return 'source'
  return canPreviewChunks(record) ? 'chunks' : 'markdown'
}

/** 旧版响应无法区分首次入库失败和重建失败。保存正文可能清除索引，两种情况都要提醒。 */
export function shouldConfirmIndexRemoval(record) {
  if (record.has_active_chunks != null) return record.has_active_chunks
  return Number(record.chunk_count) > 0 || isIndexedStatus(record.status) || isIndexFailure(record.status)
}

export const canPreviewParsed = (record) => {
  if (!record || record.is_folder) return false
  if ('has_parsed_markdown' in record) return Boolean(record.has_parsed_markdown)
  return PARSED_PREVIEW_STATUSES.has(record.status)
}

export const canPreviewOriginal = (record) => {
  if (!record || record.is_folder || record.file_type === 'url') return false
  if ('has_original_file' in record) return Boolean(record.has_original_file)
  return true
}

/** 重建期间和重建失败后仍可读旧分块。只有旧版响应需要根据状态推断。 */
export const canPreviewChunks = (record) =>
  Boolean(record && !record.is_folder && (record.has_active_chunks ?? isIndexedStatus(record.status)))

export function isIndexedStatus(status) {
  return status === 'indexed' || status === 'done'
}

function isIndexFailure(status) {
  return status === 'error_indexing' || status === 'failed'
}
