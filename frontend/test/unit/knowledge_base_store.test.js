import { after, before, test } from 'node:test'
import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'

import { createPinia, disposePinia } from 'pinia'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'
import { message } from 'ant-design-vue'

let server, documentApi, knowledgeBaseApi, backgroundJobsApi
let useKnowledgeBaseStore, useBackgroundJobsStore, useUserStore
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  ;({ documentApi, knowledgeBaseApi } = await server.ssrLoadModule('/src/apis/knowledge_api.js'))
  ;({ backgroundJobsApi } = await server.ssrLoadModule('/src/apis/background_jobs.js'))
  ;({ useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/model/knowledgeBase.js'))
  ;({ useBackgroundJobsStore } = await server.ssrLoadModule('/src/modules/background-jobs/model/jobs.js'))
  ;({ useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js'))
})

after(async () => {
  await server?.close()
  delete globalThis.localStorage
})

function setup(t) {
  const pinia = createPinia()
  const store = useKnowledgeBaseStore(pinia)
  t.after(() => {
    store.stopAutoRefresh()
    disposePinia(pinia)
  })
  return store
}

/** 等提交响应排入刷新计时器，再推进这一秒，保留文件和作业的真实回读。 */
function mockRefreshClock(t) {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  return async () => {
    await setImmediate()
    t.mock.timers.tick(1000)
  }
}

/** 暂停请求，由用例选择哪个时间点返回结果。 */
function holdRequest(t, api, method) {
  let resolve
  const read = t.mock.method(api, method, () => new Promise((done) => { resolve = done }))
  return { respond: (data) => resolve(data), mock: read.mock }
}

test('知识库目录共用首读，写入后刷新和身份切换不复用旧请求', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  user.applySession({ access_token: 'test-session', role: 'admin' })
  const reads = []
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBases', () => {
    const read = Promise.withResolvers()
    reads.push(read)
    return read.promise
  })
  const layout = store.loadKnowledgeBases()
  const catalog = store.loadKnowledgeBases()
  assert.equal(reads.length, 1)

  t.mock.method(message, 'success', () => {})
  t.mock.method(knowledgeBaseApi, 'createKnowledgeBase', async () => ({ kb_id: 'new' }))
  const create = store.createKnowledgeBase({ name: '新库', kb_type: 'milvus' })
  await setImmediate()
  assert.equal(reads.length, 2)
  reads[1].resolve({ knowledge_bases: [{ kb_id: 'new' }] })
  await create
  reads[0].resolve({ knowledge_bases: [] })
  await Promise.all([layout, catalog])
  assert.deepEqual(store.knowledgeBases, [{ kb_id: 'new' }])

  const previous = store.loadKnowledgeBases()
  await refreshProfile(server, user, { department_id: 2 })
  assert.deepEqual(store.knowledgeBases, [])
  const current = store.loadKnowledgeBases()
  reads[2].resolve({ knowledge_bases: [{ kb_id: 'old' }] })
  await previous
  assert.equal(store.state.listLoading, true)
  assert.deepEqual(store.knowledgeBases, [])
  await refreshProfile(server, user, { role: 'user' })
  const accessible = holdRequest(t, knowledgeBaseApi, 'getAccessibleKnowledgeBases')
  const personal = store.loadKnowledgeBases()
  accessible.respond({ knowledge_bases: [{ kb_id: 'shared' }] })
  await personal
  reads[3].resolve({ knowledge_bases: [{ kb_id: 'admin' }] })
  await current
  assert.deepEqual(store.knowledgeBases, [{ kb_id: 'shared' }])
  assert.equal(store.state.listLoading, false)
})

test('普通用户的导航和对话共用在途目录请求，切部门和后续重查各自读取', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  user.applySession({ access_token: 'test-session', role: 'user' })
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { agentApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
  const agents = useAgentStore()
  t.mock.method(agentApi, 'getAgents', async () => ({ agents: [] }))
  t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
  const reads = []
  t.mock.method(globalThis, 'fetch', (path) => {
    assert.equal(path, '/api/knowledge/knowledge-bases/accessible')
    const request = Promise.withResolvers()
    reads.push(request)
    return request.promise
  })

  const old = store.loadKnowledgeBases()
  await agents.initialize()
  assert.equal(reads.length, 1)
  await refreshProfile(server, user, { department_id: 2 })
  const current = store.loadKnowledgeBases()
  await agents.initialize()
  assert.equal(reads.length, 2)
  const visible = [{ name: '甲', created_at: '2026-01-01' }, { name: '乙', created_at: '2026-01-02' }]
  reads[1].resolve(Response.json({ knowledge_bases: visible }))
  await current
  reads[0].resolve(Response.json({ knowledge_bases: [{ name: '旧库' }] }))
  await old
  assert.deepEqual(agents.availableKnowledgeBases, visible)
  assert.deepEqual(store.knowledgeBases, [...visible].reverse())

  const recheck = store.loadKnowledgeBases()
  assert.equal(reads.length, 3)
  reads[2].resolve(Response.json({ knowledge_bases: [] }))
  await recheck
  assert.deepEqual(store.knowledgeBases, [])
})

test('解析和入库保留请求参数，成功后刷新文件，失败时释放提交状态', async (t) => {
  const store = setup(t)
  const refresh = mockRefreshClock(t)
  store.kbId = 'kb-submit'
  t.mock.method(message, 'success', () => {})
  t.mock.method(message, 'error', () => {})
  t.mock.method(console, 'error', () => {})
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async () => ({
    stats: { processing_count: 0 }
  }))
  t.mock.method(documentApi, 'listDocuments', async () => ({
    items: [{ file_id: 'file-result', status: 'indexed' }],
    stats: { processing_count: 0 }
  }))

  for (const [action, apiMethod, selected] of [
    ['parseFiles', 'parseDocuments', true],
    ['parsePendingFiles', 'parsePendingDocuments', false],
    ['indexFiles', 'indexDocuments', true],
    ['indexPendingFiles', 'indexPendingDocuments', false]
  ]) {
    await t.test(action, async () => {
      const params = { batch_size: 2 }
      const args = selected ? [['file-selected'], params] : [params]
      let respond
      const request = t.mock.method(documentApi, apiMethod, (...received) => {
        assert.deepEqual(received, ['kb-submit', ...args])
        assert.equal(store.state.chunkLoading, true)
        return new Promise((resolve, reject) => {
          respond = (result) => result instanceof Error ? reject(result) : resolve(result)
        })
      })
      if (selected) {
        assert.equal(await store[action]([]), undefined)
        assert.equal(request.mock.callCount(), 0)
        assert.equal(store.state.chunkLoading, false)
      }
      for (const [response, expected] of [
        [{ status: 'queued' }, true],
        [{ status: 'success' }, true],
        [{ status: 'failed' }, false],
        [new Error('offline'), false]
      ]) {
        store.documentFiles = []
        const pending = store[action](...args)
        assert.equal(store.state.chunkLoading, true)
        respond(response)
        if (expected) await refresh()
        assert.equal(await pending, expected)
        assert.equal(store.state.chunkLoading, false)
        assert.deepEqual(
          store.documentFiles,
          expected ? [{ file_id: 'file-result', status: 'indexed' }] : []
        )
      }
    })
  }
})

test('从二级目录点击全部文件会清空 parent_id 并返回根目录', async (t) => {
  const warnings = []
  t.mock.method(console, 'warn', (...args) => warnings.push(args))
  const store = setup(t)
  const requests = []

  t.mock.method(documentApi, 'listDocuments', async (kbId, params) => {
    requests.push({ kbId, params })
    return {
      items: [],
      page: 1,
      page_size: 100,
      total: 0,
      has_more: false,
      path_prefix: ''
    }
  })

  store.kbId = 'kb_1'
  store.fileBrowser.parentId = 'folder_2'
  store.folderBreadcrumbs = [
    { file_id: null, filename: '全部文件', path_prefix: '' },
    { file_id: 'folder_2', filename: '二级目录', path_prefix: '' }
  ]

  await store.goToFolder(0)

  assert.equal(store.fileBrowser.parentId, null)
  assert.deepEqual(store.folderBreadcrumbs, [
    { file_id: null, filename: '全部文件', path_prefix: '' }
  ])
  assert.deepEqual(requests, [
    {
      kbId: 'kb_1',
      params: {
        page: 1,
        page_size: 100,
        status: 'all',
        recursive: false
      }
    }
  ])
  assert.deepEqual(warnings, [])
})

test('相邻目录请求乱序返回，面包屑和文件列表只保留最后打开的目录', async (t) => {
  const store = setup(t)
  store.kbId = 'test'
  const older = holdRequest(t, documentApi, 'listDocuments')
  const first = store.enterFolder({ file_id: 'left', parent_id: null, filename: '左', is_folder: true })
  older.mock.mockImplementation(async () => ({
    items: [{ file_id: 'newer', parent_id: 'right', filename: '同名.md' }]
  }))
  await store.enterFolder({ file_id: 'right', parent_id: null, filename: '右', is_folder: true })
  older.respond({ items: [{ file_id: 'older', parent_id: 'left', filename: '同名.md' }] })
  await first
  assert.deepEqual(store.folderBreadcrumbs.map(item => item.file_id), [null, 'right'])
  assert.equal(store.fileBrowser.parentId, 'right')
  assert.deepEqual(store.documentFiles.map(item => item.file_id), ['newer'])
})

test('同一目录刷新失败会作废确认，恢复后也不能沿用旧确认', async (t) => {
  const store = setup(t)
  store.kbId = 'test'
  const file = { file_id: 'doc', parent_id: null, filename: '同名.md', status: 'indexed' }
  const list = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [file] }))
  const remove = t.mock.method(documentApi, 'deleteSelection', async () => ({ deleted_count: 1 }))
  t.mock.method(console, 'error', () => {})
  await store.loadDocumentFiles()
  store.selectedRowKeys = [file.file_id]
  store.requestBatchDeletion()
  const confirmation = store.pendingDeletion
  assert.ok(confirmation)
  list.mock.mockImplementationOnce(async () => { throw new Error('offline') })
  await store.loadDocumentFiles({ isBackground: true })
  assert.ok(store.fileBrowser.error)
  assert.deepEqual(store.selectedRowKeys, [])
  store.requestFileDeletion(file)
  assert.equal(store.pendingDeletion, null)
  await store.loadDocumentFiles()
  await store.submitDeletion(confirmation)
  assert.equal(remove.mock.callCount(), 0)
})

test('知识库提交跨账号返回时，不把旧入队任务登记给新账号', async (t) => {
  const knowledgeBase = setup(t)
  const refresh = mockRefreshClock(t)
  const user = useUserStore()
  const job_tracker = useBackgroundJobsStore()
  const detailRequests = []
  t.mock.method(backgroundJobsApi, 'fetchJobDetail', async (id) => {
    detailRequests.push(id)
    return { job: { id, status: 'success', progress: 100 } }
  })
  t.mock.method(message, 'success', () => {})
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async () => ({
    stats: { processing_count: 0 }
  }))
  t.mock.method(documentApi, 'listDocuments', async () => ({
    items: [],
    stats: { processing_count: 0 }
  }))
  for (const [action, apiMethod, args] of [
    ['addFiles', 'addDocuments', [{ items: ['fixture'], contentType: 'file', params: {} }]],
    ['parseFiles', 'parseDocuments', [['file']]],
    ['parsePendingFiles', 'parsePendingDocuments', []],
    ['indexFiles', 'indexDocuments', [['file']]],
    ['indexPendingFiles', 'indexPendingDocuments', []]
  ]) {
    await t.test(action, async () => {
      knowledgeBase.kbId = 'test-kb'
      user.applySession({ access_token: `old-${action}`, role: 'admin' })
      const request = holdRequest(t, documentApi, apiMethod)
      const pending = knowledgeBase[action](...args)
      user.logout()
      user.applySession({ access_token: `new-${action}`, role: 'admin' })
      request.respond({ status: 'queued', job_id: 'old-job' })
      await refresh()
      assert.equal(await pending, true)
      assert.deepEqual(job_tracker.jobs, [])
      assert.equal(detailRequests.includes('old-job'), false)
      const current = knowledgeBase[action](...args)
      request.respond({ status: 'queued', job_id: `new-${action}` })
      await refresh()
      assert.equal(await current, true)
      await setImmediate()
      assert.equal(job_tracker.jobs[0].id, `new-${action}`)
      assert.equal(job_tracker.jobs[0].status, 'success')
      job_tracker.reset()
    })
  }
})

test('自动入库中间状态停止轮询后，作业终态仍回读正确文件与统计', async (t) => {
  const store = setup(t)
  const refresh = mockRefreshClock(t)
  const user = useUserStore(),
    jobs = useBackgroundJobsStore()
  user.applySession({ access_token: 'file-session', role: 'admin' })
  store.kbId = 'auto-kb'
  let status = 'parsed',
    jobStatus = 'running'
  let listReads = 0
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async () => ({
    kb_id: 'auto-kb',
    stats: { processing_count: 0, token_count: status === 'indexed' ? 70 : 0 }
  }))
  t.mock.method(documentApi, 'listDocuments', async () => {
    listReads++
    return {
      items: [{ file_id: 'document', status, token_count: status === 'indexed' ? 70 : 0 }],
      stats: { processing_count: 0, token_count: status === 'indexed' ? 70 : 0 }
    }
  })
  t.mock.method(documentApi, 'addDocuments', async () => ({ status: 'queued', job_id: 'auto-job' }))
  t.mock.method(backgroundJobsApi, 'fetchJobDetail', async (id) => ({ job: { id, status: jobStatus } }))
  t.mock.method(backgroundJobsApi, 'fetchJobs', async () => ({ jobs: [{ id: 'auto-job', status: jobStatus }] }))
  t.mock.method(message, 'success', () => {})
  const pending = store.addFiles({
    items: ['document.md'],
    contentType: 'file',
    params: { auto_index: true }
  })
  await refresh()
  await pending
  assert.equal(store.documentFiles[0].status, 'parsed')
  assert.equal(store.state.autoRefresh, false)
  status = 'indexed'
  jobStatus = 'success'
  await jobs.loadJobs()
  await setImmediate()
  assert.equal(store.documentFiles[0].status, 'indexed')
  assert.equal(store.documentFiles[0].token_count, 70)
  assert.equal(store.knowledgeBase.stats.token_count, 70)
  const completedReads = listReads
  await jobs.loadJobs()
  await setImmediate()
  assert.equal(listReads, completedReads)
})

test('切库或切账号后，旧文件与统计响应不能覆盖新页面', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  for (const change of ['knowledge-base', 'account']) {
    await t.test(change, async (t) => {
      store.kbId = 'old-kb'
      user.applySession({ access_token: 'old-account' })
      const info = holdRequest(t, knowledgeBaseApi, 'getKnowledgeBaseInfo')
      const files = holdRequest(t, documentApi, 'listDocuments')
      const pending = Promise.all([
        store.getKnowledgeBaseInfo(undefined),
        store.loadDocumentFiles()
      ])
      if (change === 'knowledge-base') store.kbId = 'new-kb'
      else user.applySession({ access_token: 'new-account' })
      store.knowledgeBase = { kb_id: 'current', stats: { token_count: 99 } }
      store.documentFiles = [{ file_id: 'current' }]
      info.respond({ kb_id: 'old-kb', stats: { token_count: 1 } })
      files.respond({ items: [{ file_id: 'old-file' }] })
      await pending
      assert.equal(store.knowledgeBase.kb_id, 'current')
      assert.equal(store.knowledgeBase.stats.token_count, 99)
      assert.equal(store.documentFiles[0].file_id, 'current')
    })
  }
})

test('同库旧请求晚到不能回退入库状态，元信息不能覆盖更新的文件统计', async (t) => {
  const store = setup(t)
  store.kbId = 'same-kb'
  const snapshot = (status, count) => ({
    kb_id: 'same-kb',
    items: [{ file_id: 'document', status }],
    stats: { processing_count: 0, token_count: count }
  })
  const info = holdRequest(t, knowledgeBaseApi, 'getKnowledgeBaseInfo')
  const files = holdRequest(t, documentApi, 'listDocuments')
  const older = Promise.all([
    store.getKnowledgeBaseInfo(undefined),
    store.loadDocumentFiles()
  ])
  info.mock.mockImplementation(async () => snapshot('indexed', 70))
  files.mock.mockImplementation(async () => snapshot('indexed', 70))
  await Promise.all([
    store.getKnowledgeBaseInfo(undefined, true),
    store.loadDocumentFiles({ isBackground: true })
  ])
  assert.equal(store.state.knowledgeBaseLoading, false)
  assert.equal(store.state.lock, false)
  assert.equal(store.fileBrowser.loading, false)
  info.respond(snapshot('parsed', 0))
  files.respond(snapshot('parsed', 0))
  await older
  assert.equal(store.documentFiles[0].status, 'indexed')
  assert.equal(store.knowledgeBase.stats.token_count, 70)

  const delayed = Promise.withResolvers()
  info.mock.mockImplementationOnce(() => delayed.promise)
  const metadata = store.getKnowledgeBaseInfo(undefined)
  await store.loadDocumentFiles()
  delayed.resolve(snapshot('parsed', 0))
  await metadata
  assert.equal(store.documentFiles[0].status, 'indexed')
  assert.equal(store.knowledgeBase.stats.token_count, 70)
  assert.equal(store.knowledgeBase.files.document.status, 'indexed')
})

test('重新打开同库失败或切换部门时清除旧管理权限、文件和选中项', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  const detail = { kb_id: 'A', can_manage: true }
  t.mock.method(message, 'error', () => {})
  t.mock.method(console, 'error', () => {})
  const read = t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async () => detail)
  await store.openKnowledgeBase('A')
  store.documentFiles = [{ file_id: 'old' }]
  store.selectedRowKeys = ['old']
  read.mock.mockImplementationOnce(async () => { throw new Error('无权访问') })
  assert.equal(await store.openKnowledgeBase('A'), false)
  assert.equal(store.knowledgeBase.can_manage, undefined)
  assert.deepEqual(store.documentFiles, [])
  assert.deepEqual(store.selectedRowKeys, [])

  await store.openKnowledgeBase('A')
  assert.equal(store.knowledgeBase.can_manage, true)
  const late = Promise.withResolvers()
  read.mock.mockImplementationOnce(() => late.promise)
  const refresh = store.getKnowledgeBaseInfo(undefined, true)
  await refreshProfile(server, user, { department_id: 'new-department' })
  late.resolve(detail)
  await refresh
  assert.equal(store.knowledgeBase.can_manage, undefined)
})

test('前一库的入库延时刷新不能顶掉正在打开的知识库，旧提交也不能释放新锁', async (t) => {
  const store = setup(t)
  const tick = mockRefreshClock(t)
  t.mock.method(message, 'success', () => {})
  const read = Promise.withResolvers()
  const info = t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', () => read.promise)
  const files = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [] }))
  const index = t.mock.method(documentApi, 'indexDocuments', async () => ({ status: 'queued' }))
  store.kbId = 'A'
  const previous = store.indexFiles(['old'])
  await setImmediate()
  const opening = store.openKnowledgeBase('B')
  assert.equal(store.state.chunkLoading, false)
  await tick()
  read.resolve({ kb_id: 'B' })
  await previous
  assert.equal(await opening, true)
  assert.equal(info.mock.callCount(), 1)
  assert.equal(files.mock.callCount(), 0)

  const first = Promise.withResolvers()
  const second = Promise.withResolvers()
  index.mock.mockImplementationOnce(() => first.promise)
  const stale = store.indexFiles(['first'])
  await store.openKnowledgeBase('B')
  index.mock.mockImplementationOnce(() => second.promise)
  const current = store.indexFiles(['second'])
  first.resolve({ status: 'queued' })
  await tick()
  await stale
  assert.equal(store.state.chunkLoading, true)
  second.resolve({ status: 'queued' })
  await tick()
  await current
  assert.equal(store.state.chunkLoading, false)
})

test('批量删除只处理确认时的知识库，切换后不清空新选择', async (t) => {
  const store = setup(t)
  for (const key of ['loading', 'destroy', 'success']) t.mock.method(message, key, () => {})
  const batch = holdRequest(t, documentApi, 'deleteSelection')
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async (id) => ({ kb_id: id }))
  store.kbId = 'A'
  const ids = Array.from({ length: 51 }, (_, i) => String(i))
  t.mock.method(documentApi, 'listDocuments', async () => ({
    items: ids.map(file_id => ({ file_id, filename: file_id + '.md', status: 'indexed' }))
  }))
  await store.loadDocumentFiles()
  store.selectedRowKeys = ids
  store.requestBatchDeletion()
  const pending = store.submitDeletion(store.pendingDeletion)
  await setImmediate()
  await store.openKnowledgeBase('B')
  store.selectedRowKeys = ['current']
  batch.respond({ deleted_count: ids.length })
  await pending
  assert.deepEqual(batch.mock.calls.map(call => call.arguments[0]), ['A'])
  assert.deepEqual(store.selectedRowKeys, ['current'])
  assert.equal(store.state.batchDeleting, false)
})

for (const first of ['新目录', '删除']) {
  test(`删除期间切换目录，${first}先返回也保留新目录和删除后的全库统计`, async (t) => {
    const store = setup(t)
    store.kbId = 'A'
    t.mock.method(message, 'success', () => {})
    const batch = holdRequest(t, documentApi, 'deleteSelection')
    const folder = Promise.withResolvers()
    const listing = t.mock.method(documentApi, 'listDocuments', async (_, params) => {
      if (params.parent_id) return folder.promise
      return { items: [{ file_id: 'file', filename: 'note.md', status: 'indexed' }], total: 1 }
    })
    await store.loadDocumentFiles()
    store.selectedRowKeys = ['file']
    store.requestBatchDeletion()
    const deletion = store.submitDeletion(store.pendingDeletion)
    const opening = store.enterFolder({ file_id: 'folder', filename: '资料', parent_id: null, is_folder: true })
    const showFolder = async () => {
      folder.resolve({
        items: [{ file_id: 'other', filename: 'other.md', status: 'indexed' }],
        total: 1,
        stats: { row_count: 2, processing_count: 1 }
      })
      await opening
      store.selectedRowKeys = ['other']
    }
    if (first === '新目录') await showFolder()
    batch.respond({ deleted_count: 1, stats: { row_count: 1, processing_count: 0 } })
    await deletion
    if (first === '删除') await showFolder()
    assert.equal(listing.mock.callCount(), 2)
    assert.deepEqual(store.selectedRowKeys, ['other'])
    assert.equal(store.documentFiles[0].file_id, 'other')
    assert.equal(store.knowledgeBase.row_count, 1)
    assert.equal(store.knowledgeBase.stats.processing_count, 0)
    assert.equal(store.state.autoRefresh, false)
    assert.equal(store.state.batchDeleting, false)
  })
}

test('删除文件夹期间进入它的子目录，成功后回到原父目录', async (t) => {
  const store = setup(t)
  store.kbId = 'A'
  t.mock.method(message, 'success', () => {})
  const deletion = holdRequest(t, documentApi, 'deleteSelection')
  const parent = { file_id: 'parent', filename: '资料', parent_id: null, is_folder: true }
  const folder = { file_id: 'folder', filename: '旧版', parent_id: 'parent', is_folder: true }
  const child = { file_id: 'child', filename: '附件', parent_id: 'folder', is_folder: true }
  const contents = {
    parent: [folder],
    folder: [child],
    child: [{ file_id: 'file', filename: 'note.md', parent_id: 'child' }]
  }
  t.mock.method(documentApi, 'listDocuments', async (_, params) => {
    const items = contents[params.parent_id]
    return { items, total: items.length }
  })

  await store.enterFolder(parent)
  store.requestFileDeletion(folder)
  const deleting = store.submitDeletion(store.pendingDeletion)
  await store.enterFolder(folder)
  await store.enterFolder(child)
  store.openFileDetail('file')
  store.selectedRowKeys = ['file']
  contents.parent = []
  deletion.respond({ deleted_count: 1, stats: { row_count: 1 } })
  await deleting

  assert.deepEqual(store.folderBreadcrumbs.map(item => item.file_id), [null, 'parent'])
  assert.equal(store.fileBrowser.parentId, 'parent')
  assert.equal(store.fileDetailFileId, null)
  assert.deepEqual(store.documentFiles, [])
  assert.deepEqual(store.selectedRowKeys, [])
})

test('删除期间改排序，迟到的排序结果不能恢复已删文件', async (t) => {
  const store = setup(t)
  store.kbId = 'A'
  t.mock.method(message, 'success', () => {})
  const batch = holdRequest(t, documentApi, 'deleteSelection')
  const file = { file_id: 'file', filename: 'note.md', status: 'indexed' }
  const delayedSort = Promise.withResolvers()
  const listing = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [], total: 0 }))
  listing.mock.mockImplementationOnce(async () => ({ items: [file], total: 1 }), 0)
  listing.mock.mockImplementationOnce(() => delayedSort.promise, 1)
  await store.loadDocumentFiles()
  store.requestFileDeletion(file)
  const deletion = store.submitDeletion(store.pendingDeletion)
  const sorting = store.loadDocumentFiles({ sortBy: 'filename', sortOrder: 'ascend' })
  batch.respond({ deleted_count: 1, stats: { row_count: 0 } })
  await deletion
  delayedSort.resolve({ items: [file], total: 1, stats: { row_count: 1 } })
  await sorting
  assert.deepEqual(store.documentFiles, [])
  assert.equal(store.fileBrowser.total, 0)
  assert.equal(store.knowledgeBase.row_count, 0)
  assert.equal(store.fileBrowser.sortBy, 'filename')
  assert.equal(store.fileBrowser.loading, false)
})

test('子目录整页删除不预读路径，一次提交全部目标，冲突后重读列表', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  user.applySession({ access_token: 'test-session', role: 'admin' })
  store.kbId = 'test'
  store.fileBrowser.pageSize = 500
  t.mock.method(console, 'error', () => {})
  for (const key of ['warning', 'error']) t.mock.method(message, key, () => {})
  const targets = Array.from({ length: 500 }, (_, i) => ({
    file_id: String(i), parent_id: 'folder', filename: i + '.md', is_folder: false
  }))
  const files = targets.map(row => ({ ...row, status: 'indexed' }))
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push({ url, method: options.method, body: options.body })
    if (options.method === 'DELETE') {
      files[499].status = 'indexing'
      return Response.json({ detail: 'conflict' }, { status: 409 })
    }
    return Response.json({ items: files, total: files.length })
  })
  await store.enterFolder({ file_id: 'folder', filename: '资料', parent_id: null, is_folder: true })
  store.selectedRowKeys = files.map(file => file.file_id)
  store.requestBatchDeletion()
  assert.equal(requests.length, 1)
  await store.submitDeletion(store.pendingDeletion)
  assert.deepEqual(requests.map(req => req.method), ['GET', 'DELETE', 'GET'])
  assert.equal(requests[1].url, '/api/knowledge/knowledge-bases/test/documents/batch')
  assert.deepEqual(JSON.parse(requests[1].body), { targets })
  assert.deepEqual(store.documentFiles, files)
  assert.equal(store.state.batchDeleting, false)
  assert.deepEqual(store.selectedRowKeys, [])
})

test('删除回执显示其他页仍在处理时，首屏回读省略统计也继续轮询', async (t) => {
  const store = setup(t)
  store.kbId = 'test'
  t.mock.method(message, 'success', () => {})
  const file = { file_id: 'doc', filename: '甲.md', status: 'indexed', parent_id: null }
  const list = t.mock.method(documentApi, 'listDocuments', async () => ({ items: [] }))
  list.mock.mockImplementationOnce(async () => ({ items: [file] }))
  t.mock.method(documentApi, 'deleteSelection', async () => ({ deleted_count: 1, stats: { processing_count: 1 } }))
  await store.loadDocumentFiles()
  store.requestFileDeletion(file)
  await store.submitDeletion(store.pendingDeletion)
  assert.equal(list.mock.callCount(), 2)
  assert.equal(list.mock.calls[1].arguments[1].include_stats, false)
  assert.equal(store.state.autoRefresh, true)
  list.mock.mockImplementationOnce(async () => ({ items: [], stats: { processing_count: 0 } }))
  await store.loadDocumentFiles({ isBackground: true })
  assert.equal(store.state.autoRefresh, false)
})

test('删除确认期间管理权限被收回，即使恢复也不能执行先前的确认', async (t) => {
  const store = setup(t)
  const remove = t.mock.method(documentApi, 'deleteSelection', async () => ({}))
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async () => ({ kb_id: 'A', can_manage: true }))
  t.mock.method(documentApi, 'listDocuments', async () => ({
    items: [{ file_id: 'selected', filename: '报告.md', status: 'indexed' }]
  }))
  await store.openKnowledgeBase('A')
  await store.loadDocumentFiles()
  store.requestFileDeletion(store.documentFiles[0])
  const confirmation = store.pendingDeletion
  assert.ok(confirmation)
  store.knowledgeBase.can_manage = false
  store.knowledgeBase.can_manage = true
  assert.equal(store.pendingDeletion, null)
  await store.submitDeletion(confirmation)
  assert.equal(remove.mock.callCount(), 0)
})
