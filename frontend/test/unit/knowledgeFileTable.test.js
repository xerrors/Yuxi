import assert from 'node:assert/strict'
import test from 'node:test'
import { message, Modal } from 'ant-design-vue'
import { createPinia, disposePinia } from 'pinia'
import { createRenderer, nextTick, reactive, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createTestServer } from '../helpers/createTestServer.js'

async function setupTable(t) {
  const server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  const pinia = createPinia()
  const props = reactive({ readonly: false })
  const actions = {}
  let state, app
  t.after(async () => {
    app?.unmount()
    disposePinia(pinia)
    await server.close()
  })
  const { default: table } = await server.ssrLoadModule('/src/modules/knowledge/ui/FileTable.vue')
  const { documentApi, graphBuildApi, knowledgeBaseApi } = await server.ssrLoadModule('/src/apis/knowledge_api.js')
  t.mock.method(documentApi, 'listDocuments', async () => ({ items: [] }))
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async (kb_id) => ({ kb_id, kb_type: 'milvus' }))
  // 维持挂载，让权限变化、目录切换和关闭弹窗经过真实的 Vue 侦听器。
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  app = renderer.createApp({
    setup() {
      state = table.setup(props, { expose: (api) => Object.assign(actions, api), emit() {} })
      return () => null
    }
  }).provide(ssrContextKey, {}).use(pinia)
  app.mount({})
  const store = state.store
  await store.openKnowledgeBase('test-kb')
  await nextTick()
  const index = t.mock.method(store, 'indexFiles', async () => true)
  return { state, store, documentApi, graphBuildApi, index, props, actions }
}

test('子目录失败或迟到时，同名文件的单删、批删和确认只作用于当前目录', async (t) => {
  const { state, store, documentApi } = await setupTable(t)
  for (const key of ['error', 'info', 'loading', 'success', 'destroy']) t.mock.method(message, key, () => {})
  t.mock.method(console, 'error', () => {})
  const dialogs = []
  t.mock.method(Modal, 'confirm', options => {
    dialogs.push(options)
    return { destroy() {} }
  })
  let deleted = false
  const remove = t.mock.method(documentApi, 'deleteSelection', async () => {
    deleted = true
    return { deleted_count: 1, stats: { file_count: 1 } }
  })
  remove.mock.mockImplementationOnce(async () => { throw Object.assign(new Error('conflict'), { status: 409 }) })
  t.mock.method(message, 'warning', () => {})
  const folder = { file_id: 'sub', filename: '资料', is_folder: true, parent_id: null }
  const root = { file_id: 'root-file', filename: '同名.md', parent_id: null, status: 'indexed' }
  const child = { ...root, file_id: 'child-file', parent_id: folder.file_id }
  const list = t.mock.method(documentApi, 'listDocuments', async (_, params) => ({
    items: params.parent_id ? (deleted ? [] : [child]) : [folder, root]
  }))
  await store.loadDocumentFiles()
  state.onSelectChange([root.file_id])
  await state.handleDeleteFile(root)
  await state.handleBatchDelete()
  const failed = Promise.withResolvers()
  list.mock.mockImplementationOnce(() => failed.promise)
  const opening = state.openFolder(folder)
  assert.deepEqual(state.files.value, [])
  assert.deepEqual(store.selectedRowKeys, [])
  failed.reject(Object.assign(new Error('offline'), { status: 503 }))
  await opening
  assert.deepEqual(state.files.value, [])
  assert.deepEqual(store.knowledgeBase.files, {})
  state.onSelectChange([root.file_id])
  await state.handleDeleteFile(root)
  await state.handleBatchDelete()
  assert.equal(dialogs.length, 2)
  await Promise.all(dialogs.map(dialog => dialog.onOk()))
  assert.equal(remove.mock.callCount(), 0)

  const late = Promise.withResolvers()
  list.mock.mockImplementationOnce(() => late.promise)
  const retry = store.loadDocumentFiles()
  await state.handleBreadcrumbClick(0)
  late.resolve({ items: [child] })
  await retry
  assert.equal(store.fileBrowser.parentId, null)
  assert.deepEqual(state.files.value.map(file => file.file_id), ['sub', 'root-file'])
  await state.openFolder(folder)
  assert.deepEqual(store.folderBreadcrumbs.map(item => item.file_id), [null, 'sub'])
  await state.handleDeleteFile(child)
  const single = dialogs.at(-1)
  assert.ok((await renderToString(single.content)).includes('/资料/同名.md'))
  await single.onOk()
  await single.onOk()
  assert.equal(remove.mock.callCount(), 1)

  state.onSelectChange([root.file_id, child.file_id])
  await state.handleBatchDelete()
  assert.ok((await renderToString(dialogs.at(-1).content)).includes('/资料/同名.md'))
  await dialogs.at(-1).onOk()
  const selection = {
    targets: [{ file_id: 'child-file', filename: '同名.md', is_folder: false, parent_id: 'sub' }]
  }
  assert.equal(remove.mock.callCount(), 2)
  assert.deepEqual(remove.mock.calls[0].arguments, ['test-kb', selection])
  assert.deepEqual(remove.mock.calls[1].arguments, ['test-kb', selection])
})

test('确认删除后关闭弹窗，成功回执仍更新当前页文件和统计', async (t) => {
  const { state, store, documentApi } = await setupTable(t)
  const confirm = t.mock.method(Modal, 'confirm', () => ({ destroy() {} }))
  t.mock.method(message, 'success', () => {})
  const file = { file_id: 'doc', filename: '报告.md', parent_id: null, status: 'indexed' }
  const list = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [], total: 0 }))
  list.mock.mockImplementationOnce(async () => ({ items: [file], total: 1, stats: { row_count: 1 } }))
  const removed = Promise.withResolvers()
  t.mock.method(documentApi, 'deleteSelection', () => removed.promise)

  await store.loadDocumentFiles()
  state.handleDeleteFile(file)
  const dialog = confirm.mock.calls[0].arguments[0]
  const submitted = dialog.onOk()
  dialog.afterClose()
  removed.resolve({ deleted_count: 1, stats: { row_count: 0 } })
  await submitted

  assert.deepEqual(store.documentFiles, [])
  assert.equal(store.knowledgeBase.stats.row_count, 0)
  assert.equal(store.state.lock, false)
})

test('跨目录筛选保留批量入库，回到文件所在目录才能删除', async (t) => {
  const { actions, state, store, documentApi } = await setupTable(t)
  const confirm = t.mock.method(Modal, 'confirm', () => ({ destroy() {} }))
  const folder = { file_id: 'folder', filename: '资料', parent_id: null, is_folder: true }
  const file = { file_id: 'doc', filename: '报告.md', parent_id: folder.file_id, status: 'parsed' }
  t.mock.method(documentApi, 'listDocuments', async (_, params) => ({
    items: params.recursive || params.parent_id ? [file] : [folder]
  }))
  await actions.applyStatusFilter('parsed')
  state.onSelectChange([file.file_id])
  assert.equal(state.canBatchIndex.value, true)
  assert.equal(state.canBatchDelete.value, false)
  await state.handleDeleteFile(file)
  await state.handleBatchDelete()
  assert.equal(confirm.mock.callCount(), 0)
  await actions.applyStatusFilter('all')
  assert.deepEqual(store.selectedRowKeys, [])
  await state.openFolder(store.documentFiles[0])
  state.onSelectChange([file.file_id])
  assert.equal(state.canBatchDelete.value, true)
  await state.handleBatchDelete()
  assert.equal(confirm.mock.callCount(), 1)
})

test('删除冲突后列表读取失败，旧行不能再次用于确认', async (t) => {
  const { state, store, documentApi } = await setupTable(t)
  t.mock.method(message, 'warning', () => {})
  t.mock.method(console, 'error', () => {})
  const confirm = t.mock.method(Modal, 'confirm', () => ({ destroy() {} }))
  const row = { file_id: 'doc', filename: '原名.md', status: 'indexed', parent_id: null }
  const list = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [row] }))
  t.mock.method(documentApi, 'deleteSelection', async () => {
    throw Object.assign(new Error('conflict'), { status: 409 })
  })
  await store.loadDocumentFiles()
  await state.handleDeleteFile(row)
  list.mock.mockImplementationOnce(async () => { throw new Error('offline') })
  await confirm.mock.calls[0].arguments[0].onOk()
  assert.deepEqual(store.documentFiles, [])
  assert.deepEqual(store.knowledgeBase.files, {})
  await state.handleDeleteFile(row)
  assert.equal(confirm.mock.callCount(), 1)
})

test('选中项开始入库会作废整批确认，重新确认后一次删除，刷新失败不恢复已删行', async (t) => {
  const { state, store, documentApi } = await setupTable(t)
  t.after(() => store.stopAutoRefresh())
  for (const key of ['error', 'warning', 'info', 'loading', 'destroy', 'success']) t.mock.method(message, key, () => {})
  t.mock.method(console, 'error', () => {})
  const confirm = t.mock.method(Modal, 'confirm', () => ({ destroy() {} }))
  const batch = t.mock.method(documentApi, 'deleteSelection', async () => {
    assert.equal(list.mock.callCount(), 3)
    return { deleted_count: 2, stats: { row_count: 0 } }
  })
  const row = { file_id: 'doc', filename: '报告.md', parent_id: null, status: 'indexed' }
  const other = { ...row, file_id: 'other', filename: '计划.md' }
  const list = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [{ ...row }, other] }))
  await store.loadDocumentFiles()
  state.onSelectChange([row.file_id, other.file_id])
  await state.handleBatchDelete()
  row.status = 'indexing'
  await store.loadDocumentFiles({ isBackground: true })
  await state.handleBatchDelete()
  assert.equal(confirm.mock.callCount(), 1)
  assert.equal(state.canBatchDelete.value, false)

  row.status = 'indexed'
  await store.loadDocumentFiles()
  await confirm.mock.calls[0].arguments[0].onOk()
  assert.equal(batch.mock.callCount(), 0)
  await state.handleBatchDelete()
  list.mock.mockImplementationOnce(async () => { throw Object.assign(new Error('offline'), { status: 503 }) })
  await confirm.mock.calls[1].arguments[0].onOk()
  assert.equal(batch.mock.callCount(), 1)
  assert.deepEqual(batch.mock.calls[0].arguments[1].targets.map(file => file.file_id), ['doc', 'other'])
  assert.equal(list.mock.callCount(), 4)
  assert.equal(list.mock.calls.at(-1).arguments[1].include_stats, false)
  assert.equal(store.knowledgeBase.row_count, 0)
  assert.deepEqual(store.documentFiles, [])
  assert.deepEqual(store.selectedRowKeys, [])
})

test('详情组件尚未加载时改点其他文件，普通阅读和重开都不沿用编辑请求', async (t) => {
  const { state, store } = await setupTable(t)
  const file = { file_id: 'A', status: 'parsed' }
  state.editFileMarkdown(file)
  assert.equal(store.fileDetailFileId, 'A')
  assert.equal(store.state.markdownEditRequested, true)
  state.openFileDetail({ file_id: 'B', status: 'parsed' })
  assert.equal(store.fileDetailFileId, 'B')
  assert.equal(store.state.markdownEditRequested, false)
  state.editFileMarkdown(file)
  store.closeFileDetail()
  store.openFileDetail('A')
  assert.equal(store.state.markdownEditRequested, false)
})

test('创建目录连按只提交一次，旧响应不能关闭后来打开的重命名窗口', async (t) => {
  const { state, actions, documentApi } = await setupTable(t)
  t.mock.method(message, 'success', () => {})
  const pending = Promise.withResolvers()
  const create = t.mock.method(documentApi, 'createFolder', () => pending.promise)
  const rename = t.mock.method(documentApi, 'renameFolder', async () => ({}))
  actions.showCreateFolderModal('parent')
  state.folderDialog.value.name = '子目录'
  const first = state.saveFolder()
  const second = state.saveFolder()
  assert.deepEqual(create.mock.calls.map((call) => call.arguments), [['test-kb', '子目录', 'parent']])
  state.folderDialog.value = null
  state.showRenameFolderModal({ file_id: 'another', filename: '旧名称' })
  state.folderDialog.value.name = '新名称'
  pending.resolve({})
  await Promise.all([first, second])
  await state.saveFolder()
  assert.deepEqual(rename.mock.calls[0].arguments, ['test-kb', 'another', '新名称'])
  assert.equal(state.folderDialog.value, null)
})

test('清图期间撤权再恢复，旧请求不能锁死文件操作或提前解锁新的提交', async (t) => {
  const { state, store, props, graphBuildApi } = await setupTable(t)
  const notice = t.mock.method(message, 'success', () => {})
  const old = Promise.withResolvers()
  const next = Promise.withResolvers()
  const clear = t.mock.method(graphBuildApi, 'clearFile', () => next.promise)
  clear.mock.mockImplementationOnce(() => old.promise)
  const file = { file_id: 'old', chunk_count: 1, status: 'indexed', has_original_file: true }
  store.knowledgeBase.can_manage = true
  state.handleClearFileGraph(file)
  const first = state.submitClearFileGraph()
  store.knowledgeBase.can_manage = false
  props.readonly = true
  store.knowledgeBase.can_manage = true
  props.readonly = false
  assert.equal(state.canReparseDocument(file), true)
  state.handleClearFileGraph({ ...file, file_id: 'new' })
  const second = state.submitClearFileGraph()
  old.resolve({})
  await first
  const duplicate = state.submitClearFileGraph()
  assert.equal(notice.mock.callCount(), 0)
  assert.equal(state.canReparseDocument(file), false)
  assert.deepEqual(clear.mock.calls.map((call) => call.arguments[1]), ['old', 'new'])
  next.resolve({})
  await Promise.all([second, duplicate])
  assert.equal(notice.mock.callCount(), 1)
  assert.equal(state.canReparseDocument(file), true)
})

test('手动刷新期间合并重复点击，完成后可以再次刷新', async (t) => {
  const { state, documentApi } = await setupTable(t)
  const pending = Promise.withResolvers()
  const list = t.mock.method(documentApi, 'listDocuments', () => pending.promise)
  const first = state.handleRefresh()
  const second = state.handleRefresh()
  assert.equal(list.mock.callCount(), 1)
  pending.resolve({ items: [] })
  await Promise.all([first, second])
  await state.handleRefresh()
  assert.equal(list.mock.callCount(), 2)
})

test('先点的文件参数晚到时，单文件入库提交后点的文件和匹配的参数，不清除多选', async (t) => {
  const { state, store, documentApi, index } = await setupTable(t)
  store.selectedRowKeys = ['other']
  let finish
  t.mock.method(documentApi, 'getDocumentInfo', () => new Promise((resolve) => { finish = resolve }))
  const first = state.handleIndexFile({ file_id: 'first', status: 'parsed' })
  await state.handleIndexFile({
    file_id: 'second',
    status: 'error_indexing',
    processing_params: { chunk_preset_id: 'second-preset' }
  })
  finish({ meta: { processing_params: { chunk_preset_id: 'first-preset' } } })
  await first
  await state.handleConfigConfirm()
  assert.deepEqual(index.mock.calls[0].arguments, [['second'], { chunk_preset_id: 'second-preset' }])
  assert.deepEqual(store.selectedRowKeys, ['other'])
})

test('依次打开入库、解析和重试解析，旧参数晚到也只能提交最后选中的文件和 OCR 引擎', async (t) => {
  const { state, store, documentApi, index } = await setupTable(t)
  const parse = t.mock.method(store, 'parseFiles', async () => true)
  const slow = Promise.withResolvers()
  t.mock.method(documentApi, 'getDocumentInfo', () => slow.promise)
  const first = state.handleIndexFile({ file_id: 'first', status: 'parsed' })
  const second = state.handleParseFile({ file_id: 'second', status: 'uploaded' })
  await state.handleParseFile({
    file_id: 'third',
    status: 'error_parsing',
    processing_params: { ocr_engine: 'third-engine' }
  })
  slow.resolve({ meta: { processing_params: { ocr_engine: 'old-engine' } } })
  await Promise.all([first, second])
  state.handleOcrOptionsLoaded({ default_engine: 'default-engine' })
  await state.handleConfigConfirm()
  assert.deepEqual(parse.mock.calls[0].arguments, [['third'], { ocr_engine: 'third-engine' }])
  assert.equal(index.mock.callCount(), 0)
})

test('切换目录后，旧文件的重新解析配置不能复活或覆盖新的解析请求', async (t) => {
  const { state, store, documentApi } = await setupTable(t)
  t.mock.method(message, 'success', () => {})
  const slow = Promise.withResolvers()
  t.mock.method(documentApi, 'getDocumentInfo', () => slow.promise)
  const reparse = t.mock.method(documentApi, 'reparseDocument', async () => ({}))
  const parse = t.mock.method(store, 'parseFiles', async () => true)
  const file = { file_id: 'old', status: 'done', has_original_file: true }
  const pending = state.handleReparseDocument(file)
  await store.enterFolder({ is_folder: true, file_id: 'other' })
  slow.resolve({ meta: { processing_params: { ocr_engine: 'old-engine' } } })
  await pending
  await state.handleConfigConfirm()
  assert.equal(reparse.mock.callCount(), 0)
  await state.handleParseFile({ file_id: 'new', status: 'uploaded', processing_params: {} })
  state.handleOcrOptionsLoaded({ default_engine: 'default-engine' })
  await state.handleConfigConfirm()
  assert.deepEqual(parse.mock.calls[0].arguments, [['new'], { ocr_engine: 'default-engine' }])
  await store.goToFolder(0)
  await state.handleReparseDocument(file)
  await state.handleConfigConfirm()
  assert.deepEqual(reparse.mock.calls[0].arguments, ['test-kb', 'old', { ocr_engine: 'old-engine' }])
})

test('撤权或重进同库会使待处理操作失效，旧提交回执不能关闭新弹窗或清空新选择', async (t) => {
  const { state, store, actions, props, index } = await setupTable(t)
  const slow = Promise.withResolvers()
  const pending = t.mock.method(store, 'indexPendingFiles', () => slow.promise)
  assert.equal(actions.startPendingIndex(3), true)
  props.readonly = true
  assert.equal(actions.startPendingParse(2), false)
  props.readonly = false
  await state.handleConfigConfirm()
  assert.equal(pending.mock.callCount(), 0)
  actions.startPendingIndex(2)
  const submitted = state.handleConfigConfirm()
  assert.equal(pending.mock.callCount(), 1)
  await store.openKnowledgeBase(store.kbId)
  store.selectedRowKeys = ['other']
  await state.handleIndexFile({ file_id: 'new', status: 'parsed', processing_params: {} })
  slow.resolve(true)
  await submitted
  await state.handleConfigConfirm()
  assert.deepEqual(index.mock.calls[0].arguments, [['new'], {}])
  assert.deepEqual(store.selectedRowKeys, ['other'])
})

test('混合多选按勾选顺序分派，批量入库失败保留选择，重试成功清空', async (t) => {
  const { state, store, index } = await setupTable(t)
  store.documentFiles = [
    { file_id: 'folder', is_folder: true, status: 'done' },
    { file_id: 'new', status: 'parsed' },
    { file_id: 'upload', status: 'uploaded' },
    { file_id: 'busy', status: 'processing' },
    { file_id: 'retry', status: 'error_parsing' },
    { file_id: 'existing', status: 'done' }
  ]
  state.onSelectAllChange({ target: { checked: true } })
  assert.deepEqual(store.selectedRowKeys, ['new', 'upload', 'retry', 'existing'])
  store.state.lock = true
  state.onSelectAllChange({ target: { checked: false } })
  state.onSelectChange([])
  assert.deepEqual(store.selectedRowKeys, ['new', 'upload', 'retry', 'existing'])
  store.state.lock = false
  const keys = ['existing', 'missing', 'retry', 'folder', 'new', 'busy', 'upload']
  state.onSelectChange(keys)
  assert.deepEqual(store.selectedRowKeys, ['existing', 'retry', 'new', 'upload'])
  store.selectedRowKeys = [...keys]
  const parse = t.mock.method(store, 'parseFiles', async () => true)
  state.handleBatchParse()
  state.handleOcrOptionsLoaded({ default_engine: 'test' })
  await state.handleConfigConfirm()
  assert.deepEqual(parse.mock.calls[0].arguments[0], ['retry', 'upload'])
  assert.deepEqual(store.selectedRowKeys, [])

  store.selectedRowKeys = [...keys]
  index.mock.mockImplementationOnce(async () => false)
  state.handleBatchIndex()
  await state.handleConfigConfirm()
  assert.deepEqual(store.selectedRowKeys, keys)
  await state.handleConfigConfirm()
  assert.deepEqual(index.mock.calls.map((call) => call.arguments[0]), [
    ['existing', 'new'],
    ['existing', 'new']
  ])
  assert.deepEqual(store.selectedRowKeys, [])
})

test('重入库参数读取失败会提示，重试可提交同一文件', async (t) => {
  const { state, documentApi, index } = await setupTable(t)
  const notice = t.mock.method(message, 'error', () => {})
  const detail = t.mock.method(documentApi, 'getDocumentInfo', async () => ({ meta: {} }))
  detail.mock.mockImplementationOnce(async () => { throw new Error('请求超时') })
  const file = { file_id: 'existing', status: 'indexed' }
  await state.handleIndexFile(file)
  assert.equal(notice.mock.callCount(), 1)
  assert.equal(index.mock.callCount(), 0)
  await state.handleIndexFile(file)
  await state.handleConfigConfirm()
  assert.deepEqual(index.mock.calls[0].arguments, [['existing'], {}])
})
