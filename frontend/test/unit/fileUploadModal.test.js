import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createPinia, disposePinia } from 'pinia'
import { createRenderer, nextTick, ssrContextKey } from 'vue'
import { message } from 'ant-design-vue'
import { createTestServer } from '../helpers/createTestServer.js'

let server, FileUploadModal, documentApi, fileApi, knowledgeBaseApi, useKnowledgeBaseStore
before(async () => {
  globalThis.localStorage = { getItem: () => null, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true } })
  ;({ documentApi, fileApi, knowledgeBaseApi } = await server.ssrLoadModule('/src/apis/knowledge_api.js'))
  ;({ useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/model/knowledgeBase.js'))
  ;({ default: FileUploadModal } = await server.ssrLoadModule('/src/modules/knowledge/ui/FileUploadModal.vue'))
})

after(async () => {
  await server?.close()
  delete globalThis.localStorage
})

const renderer = createRenderer({
  createComment: () => ({}), insert() {}, remove() {}, parentNode: () => null, nextSibling: () => null
})

/** 保留实际弹窗生命周期与知识库访问代次，只替换网络和页面宿主。 */
async function mountUpload(t, readTypes = async () => ({ file_types: ['txt'] })) {
  const pinia = createPinia()
  const store = useKnowledgeBaseStore(pinia)
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async (kb_id) => ({ kb_id }))
  const types = t.mock.method(fileApi, 'getSupportedFileTypes', readTypes)
  await store.openKnowledgeBase('A')
  const events = []
  const app = renderer.createApp({ ...FileUploadModal, render: () => null }, {
    'onUpdate:visible': (open) => { events.push(open); props.visible = open },
    onSuccess: () => events.push('success')
  })
  app.use(pinia)
  app.provide(ssrContextKey, {})
  app.mount({})
  const { props, setupState: view } = app._instance
  const unmount = () => { if (app._instance) app.unmount() }
  t.after(() => { unmount(); store.stopAutoRefresh(); disposePinia(pinia) })
  async function open(mode) {
    props.mode = mode
    props.currentFolderId = 'folder'
    props.visible = true
    await nextTick()
    view.processingParams.ocr_engine = 'disable'
    events.length = 0
  }
  return { view, store, open, events, unmount, types }
}

const response = { file_path: 'file.txt', content_hash: 'hash', size: 0 }

test('文件已提交后在刷新前关窗，重开时不能再提交同一份暂存文件', async (t) => {
  const { view, open } = await mountUpload(t)
  await open('file')
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const submit = t.mock.method(documentApi, 'addDocuments', async () => ({ status: 'queued' }))
  t.mock.method(documentApi, 'listDocuments', async () => ({ items: [] }))
  const success = t.mock.method(message, 'success', () => {})
  globalThis.XMLHttpRequest = class {
    upload = {}
    open() {}
    setRequestHeader() {}
    send() {
      this.status = 200
      this.responseText = JSON.stringify(response)
      this.onload()
    }
  }
  t.after(() => { delete globalThis.XMLHttpRequest })
  const file = Object.assign(new File(['body'], 'file.txt'), { uid: 'current' })
  view.customRequest({
    file,
    onSuccess(data) {
      const done = { name: file.name, uid: file.uid, status: 'done', response: data }
      view.handleFileUpload({ file: done, fileList: [done] })
    },
    onError: assert.fail
  })
  await setImmediate()
  assert.equal(view.canSubmit, true)
  const upload = view.chunkData()
  await setImmediate()
  assert.equal(success.mock.callCount(), 1)
  assert.equal(view.chunkLoading, true)
  view.handleCancel()
  await nextTick()
  t.mock.timers.tick(1000)
  await upload
  await open('file')
  assert.equal(view.canSubmit, false)
  assert.deepEqual(view.fileList, [])
  assert.equal(view.chunkLoading, false)
  assert.deepEqual(submit.mock.calls.map(call => call.arguments[1]), [['file.txt']])
})

test('旧文件夹枚举结束时，不能覆盖新模式的文件或清除共用提交锁', async (t) => {
  const { view, store, open } = await mountUpload(t)
  await open('folder')
  const oldChange = view.handleFileUpload
  view.uploadMode = 'file'
  const fresh = { uid: 'new', name: 'new.txt' }
  view.handleFileUpload({ file: fresh, fileList: [fresh] })
  store.state.chunkLoading = true
  const stale = { uid: 'old', name: 'old.txt' }
  oldChange({ file: stale, fileList: [stale] })
  await nextTick()
  assert.deepEqual(view.fileList, [fresh])
  assert.equal(view.chunkLoading, true)
  view.uploadMode = 'folder'
  oldChange({ file: stale, fileList: [stale] })
  assert.deepEqual(view.fileList, [])
  assert.equal(store.state.chunkLoading, true)
})

for (const next of ['B', 'A']) {
  test('个人空间导入期间重新进入知识库 ' + next + '，旧文件不能提交或释放新锁', async (t) => {
    const { view, store, open, events } = await mountUpload(t)
    const pending = Promise.withResolvers()
    t.mock.method(fileApi, 'importWorkspaceFiles', () => pending.promise)
    const submit = t.mock.method(store, 'addFiles', async () => true)
    await open('workspace')
    view.selectedWorkspacePaths = ['/old.txt']
    const upload = view.chunkData()
    assert.equal(view.chunkLoading, true)
    await store.openKnowledgeBase(next)
    await nextTick()
    const closed = !view.visible
    await open('workspace')
    view.selectedWorkspacePaths = ['/new.txt']
    store.state.chunkLoading = true
    pending.resolve({ items: [response] })
    await upload
    assert.equal(submit.mock.callCount(), 0)
    assert.equal(closed, true)
    assert.deepEqual(view.selectedWorkspacePaths, ['/new.txt'])
    assert.equal(store.state.chunkLoading, true)
    assert.deepEqual(events, [])
  })
}

test('上传成功迟于关窗重开，保留新一批文件和锁，文件夹来源路径照常提交', async (t) => {
  const { view, store, open, events } = await mountUpload(t)
  const pending = Promise.withResolvers()
  const submit = t.mock.method(store, 'addFiles', () => pending.promise)
  await open('folder')
  view.fileList = [
    { name: 'file.txt', status: 'done', response, webkitRelativePath: 'dir/file.txt' },
    { name: 'bad.txt', status: 'error' }
  ]
  const upload = view.chunkData()
  await setImmediate()
  assert.deepEqual(submit.mock.calls[0].arguments[0], {
    items: ['file.txt'], contentType: 'file', parentId: 'folder',
    params: {
      ocr_engine: 'disable', content_hashes: { 'file.txt': 'hash' },
      file_sizes: { 'file.txt': 0 }, source_paths: { 'file.txt': 'dir/file.txt' }
    }
  })
  view.handleCancel()
  await nextTick()
  await open('folder')
  view.fileList = [{ name: 'new.txt' }]
  store.state.chunkLoading = true
  pending.resolve(true)
  await upload
  assert.deepEqual(view.fileList, [{ name: 'new.txt' }])
  assert.equal(store.state.chunkLoading, true)
  assert.deepEqual(events, [])
})

for (const mode of ['url', 'workspace']) {
  test(mode + ' 提交后关窗并追加新项，迟到的成功回执只移除原提交项', async (t) => {
    const { view, store, open, events } = await mountUpload(t)
    const pending = Promise.withResolvers()
    t.mock.method(fileApi, 'importWorkspaceFiles', async () => ({ items: [response] }))
    const submit = t.mock.method(store, 'addFiles', () => pending.promise)
    const urls = mode === 'url'
    const list = urls ? 'urlList' : 'selectedWorkspacePaths'
    const original = urls ? { status: 'success', data: response } : '/old.txt'
    const fresh = urls ? { status: 'success', data: { file_path: 'new.txt' } } : '/new.txt'
    await open(mode)
    view[list] = [original]
    const upload = view.chunkData()
    await setImmediate()
    assert.deepEqual(submit.mock.calls[0].arguments[0].items, ['file.txt'])
    view.handleCancel()
    await nextTick()
    await open(mode)
    view[list].push(fresh)
    store.state.chunkLoading = true
    pending.resolve(true)
    await upload
    assert.deepEqual(view[list], [fresh])
    assert.equal(store.state.chunkLoading, true)
    assert.deepEqual(events, [])
  })
}

test('弹窗卸载后，不能提交刚返回的个人空间暂存文件', async (t) => {
  const { view, store, open, events, unmount } = await mountUpload(t)
  const pending = Promise.withResolvers()
  t.mock.method(fileApi, 'importWorkspaceFiles', () => pending.promise)
  const submit = t.mock.method(store, 'addFiles', async () => true)
  await open('workspace')
  view.selectedWorkspacePaths = ['/file.txt']
  const upload = view.chunkData()
  unmount()
  pending.resolve({ items: [response] })
  await upload
  assert.equal(submit.mock.callCount(), 0)
  assert.deepEqual(events, [])
})

test('旧 URL 抓取不能结束新一批加载，只提交新库成功项，拒绝提交后可重试', async (t) => {
  const { view, store, open, events } = await mountUpload(t)
  const first = Promise.withResolvers()
  const second = Promise.withResolvers()
  t.mock.method(fileApi, 'fetchUrl', (_, id) => id === 'A' ? first.promise : second.promise)
  await open('url')
  view.newUrl = 'https://example.test/old'
  const oldFetch = view.handleFetchUrls()
  await store.openKnowledgeBase('B')
  await nextTick()
  await open('url')
  view.newUrl = 'https://example.test/new'
  const newFetch = view.handleFetchUrls()
  first.resolve({ file_path: 'old.txt' })
  await oldFetch
  assert.equal(view.fetchingUrls, true)
  assert.equal(view.canSubmit, false)
  second.resolve({ ...response, filename: 'new.txt' })
  await newFetch
  assert.equal(view.canSubmit, true)
  const submit = t.mock.method(store, 'addFiles', async () => false)
  await view.chunkData()
  assert.deepEqual(events, [])
  assert.equal(view.urlList.length, 1)
  assert.deepEqual(submit.mock.calls[0].arguments[0].params._preprocessed_map, {
    'file.txt': { path: 'file.txt', content_hash: 'hash', file_size: 0, filename: 'new.txt' }
  })
  submit.mock.mockImplementation(async () => true)
  await view.chunkData()
  assert.deepEqual(events, ['success', false])
  assert.deepEqual(view.urlList, [])
})

test('文件类型只在首次选文件时读取，慢响应期间不放宽本地和个人空间的筛选', async (t) => {
  const request = Promise.withResolvers()
  const { view, open, types } = await mountUpload(t, () => request.promise)
  assert.equal(types.mock.callCount(), 0)
  await open('url')
  assert.equal(types.mock.callCount(), 0)
  view.uploadMode = 'workspace'
  await nextTick()
  assert.equal(types.mock.callCount(), 1)
  assert.equal(view.isWorkspaceFileSelectable({ name: 'test.txt' }), false)
  view.handleCancel()
  await nextTick()
  await open('folder')
  assert.notEqual(view.beforeUpload({ name: 'test.txt' }), true)
  request.resolve({ file_types: [' CSV ', '.csv', 'pdf', '.zip'] })
  await setImmediate()
  assert.equal(view.beforeUpload({ name: 'table.CSV' }), true)
  assert.notEqual(view.beforeUpload({ name: 'test.txt' }), true)
  assert.equal(view.isWorkspaceFileSelectable({ path: '/test.zip' }), true)
  assert.equal(view.isWorkspaceFileSelectable({ path: '/test.txt' }), false)
  view.uploadMode = 'file'
  await nextTick()
  assert.equal(types.mock.callCount(), 1)
})

test('部署未返回文件类型时，保留默认格式和压缩包筛选', async (t) => {
  const { view, open } = await mountUpload(t, async () => ({}))
  await open('folder')
  assert.equal(view.beforeUpload({ name: 'report.pdf' }), true)
  assert.equal(view.beforeUpload({ name: 'archive.zip' }), true)
  assert.equal(view.isWorkspaceFileSelectable({ name: 'unknown.exe' }), false)
})
