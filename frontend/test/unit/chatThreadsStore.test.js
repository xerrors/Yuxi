import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { setImmediate } from 'node:timers'

import { createPinia, disposePinia } from 'pinia'
import { createTestServer } from '../helpers/createTestServer.js'

let server, threadApi, useChatThreadsStore, useUserStore
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  ;({ threadApi } = await server.ssrLoadModule('/src/apis/agent_api.js'))
  ;({ useChatThreadsStore } = await server.ssrLoadModule('/src/modules/session/model/chatThreads.js'))
  ;({ useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js'))
})

after(async () => {
  await server?.close()
  delete globalThis.localStorage
})

function setup(t) {
  const pinia = createPinia()
  t.after(() => disposePinia(pinia))
  return useChatThreadsStore(pinia)
}

test('旧账号的新建请求结束时保留新账号的导航锁', (t) => {
  const store = setup(t)
  const user = useUserStore()
  user.applySession({ user_id: 'first-user', access_token: 'test-session' })
  const finishFirst = store.beginThreadCreation()
  user.applySession({ user_id: 'second-user', access_token: 'test-session' })
  assert.equal(store.threadCreationInFlight, false)
  const finishSecond = store.beginThreadCreation()
  finishFirst()
  assert.equal(store.threadCreationInFlight, true)
  finishSecond()
  assert.equal(store.threadCreationInFlight, false)
})

test('重新登录不排在旧请求后面，旧列表回执和未开始的归档都不能影响本次登录', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  const login = () => user.applySession({ user_id: 1, access_token: 'same-account', role: 'user' })
  const started = Promise.withResolvers()
  const held = Promise.withResolvers()
  const archive = t.mock.method(threadApi, 'archiveThread', async () => ({}))
  let first = true
  t.mock.method(threadApi, 'getThreads', async (_agent, _limit, _after, { isPinned }) => {
    if (isPinned) return { data: [], has_more: false }
    if (first) {
      first = false
      started.resolve()
      return held.promise
    }
    return { data: [{ id: 'current' }], has_more: false }
  })
  login()
  const oldRead = store.loadThreads()
  await started.promise
  const queued = store.archiveThread('current')
  login()
  const currentRead = store.loadThreads()
  await new Promise(setImmediate)
  const beforeOldResponse = store.threads.map(({ id }) => id)
  held.resolve({ data: [{ id: 'previous' }], has_more: false })
  await Promise.all([oldRead, queued, currentRead])
  assert.deepEqual(beforeOldResponse, ['current'])
  assert.equal(archive.mock.callCount(), 0)
  assert.deepEqual(store.threads.map(({ id }) => id), ['current'])
})

test('Project 删除后列表只移除对应 Session', (t) => {
  const store = setup(t)
  store.threads = [
    { id: 'a', yuxi: { project_id: 'project-a' } },
    { id: 'b', yuxi: { project_id: 'project-b' } }
  ]
  assert.deepEqual(store.removeThreadsByProject('project-a'), ['a'])
  assert.deepEqual(store.threads, [{ id: 'b', yuxi: { project_id: 'project-b' } }])
})

for (const mutation of ['pin', 'archive', 'create', 'detail']) {
  test(`列表游标不被 ${mutation} 操作改变，下一页保留边界 Session`, async (t) => {
    const store = setup(t)
    const calls = []
    t.mock.method(threadApi, 'getThreads', async (_agentId, limit, after, { isPinned } = {}) => {
      if (isPinned) return { data: [], last_id: null, has_more: false }
      calls.push({ limit, after })
      return !after
        ? {
            object: 'list',
            data: [
              { id: 'first', yuxi: { is_pinned: true } },
              { id: 'boundary', yuxi: {} }
            ],
            last_id: 'boundary',
            has_more: true
          }
        : { object: 'list', data: [{ id: 'next', yuxi: {} }], last_id: 'next', has_more: false }
    })
    t.mock.method(threadApi, 'updateThread', async () => ({ id: 'boundary', yuxi: { is_pinned: true } }))
    t.mock.method(threadApi, 'archiveThread', async () => ({ id: 'boundary', yuxi: { archived: true } }))
    t.mock.method(threadApi, 'createThread', async () => ({ id: 'created', yuxi: {} }))
    await store.loadThreads()
    if (mutation === 'pin') await store.updateThread('boundary', null, true)
    if (mutation === 'archive') await store.archiveThread('boundary')
    if (mutation === 'create') await store.createThread('agent')
    if (mutation === 'detail') {
      store.updateThreadSummary('child', { status: 'in_progress' })
      assert.equal(store.threads.some(session => session.id === 'child'), false)
    }
    await store.loadMoreThreads()
    assert.deepEqual(calls, [
      { limit: 100, after: undefined },
      { limit: 100, after: 'boundary' }
    ])
    assert.equal(
      store.threads.some((session) => session.id === 'next'),
      true
    )
    assert.equal(store.hasMoreThreads, false)
  })
}

test('下一页与归档串行执行，归档结果不会重新出现在列表', async (t) => {
  const store = setup(t)
  let resolvePage
  const operations = []
  t.mock.method(threadApi, 'getThreads', async (_agentId, _limit, after, { isPinned } = {}) => {
    if (isPinned) return { data: [], last_id: null, has_more: false }
    if (!after)
      return { data: [{ id: 'boundary', yuxi: {} }], last_id: 'boundary', has_more: true }
    operations.push('page')
    return new Promise((resolve) => {
      resolvePage = resolve
    })
  })
  t.mock.method(threadApi, 'archiveThread', async () => {
    operations.push('archive')
  })
  await store.loadThreads()
  const loading = store.loadMoreThreads()
  await new Promise(setImmediate)
  const archiving = store.archiveThread('boundary')
  assert.deepEqual(operations, ['page'])
  resolvePage({ data: [{ id: 'next', yuxi: {} }], last_id: 'next', has_more: false })
  await Promise.all([loading, archiving])
  assert.deepEqual(operations, ['page', 'archive'])
  assert.deepEqual(
    store.threads.map((session) => session.id),
    ['next']
  )
})

test('较老的置顶 Session 始终展示，刷新状态不改变普通列表游标', async (t) => {
  const store = setup(t)
  let pinnedStatus = 'idle'
  const nextCursors = []
  t.mock.method(threadApi, 'getThreads', async (_agentId, _limit, after, { isPinned } = {}) => {
    if (isPinned)
      return {
        data: [{ id: 'old-pin', status: pinnedStatus, yuxi: { is_pinned: true } }],
        last_id: 'old-pin',
        has_more: false
      }
    if (after) nextCursors.push(after)
    return after
      ? { data: [{ id: 'next', yuxi: {} }], last_id: 'next', has_more: false }
      : { data: [{ id: 'newest', yuxi: {} }], last_id: 'newest', has_more: true }
  })
  await store.loadThreads()
  assert.deepEqual(
    store.threads.map((item) => item.id),
    ['newest', 'old-pin']
  )
  pinnedStatus = 'in_progress'
  await store.syncThreadStatuses()
  assert.equal(store.threads.find((item) => item.id === 'old-pin').status, 'in_progress')
  await store.loadMoreThreads()
  assert.deepEqual(nextCursors, ['newest'])
  assert.deepEqual(
    store.threads.map((item) => item.id),
    ['newest', 'old-pin', 'next']
  )
})

test('后台状态读取与改名串行，迟到资源不会覆盖已保存的标题', async (t) => {
  const store = setup(t)
  let resolvePage
  const writes = []
  t.mock.method(threadApi, 'getThreads', async (_agentId, _limit, _after, { isPinned } = {}) => {
    if (isPinned) return { data: [], last_id: null, has_more: false }
    return new Promise((resolve) => {
      resolvePage = resolve
    })
  })
  t.mock.method(threadApi, 'updateThread', async () => {
    writes.push('rename')
    return { id: 'session', yuxi: { title: '已保存的新标题' } }
  })
  store.threads = [{ id: 'session', yuxi: { title: '旧标题' } }]
  const syncing = store.syncThreadStatuses()
  await new Promise(setImmediate)
  const renamed = store.updateThread('session', '已保存的新标题')
  assert.deepEqual(writes, [])
  resolvePage({
    data: [{ id: 'session', status: 'idle', yuxi: { title: '旧标题' } }],
    has_more: false
  })
  await Promise.all([syncing, renamed])
  assert.deepEqual(writes, ['rename'])
  assert.equal(store.threads[0].yuxi.title, '已保存的新标题')
})

test('侧栏离开后跳过排队的状态刷新，保留用户发起的列表读取', async (t) => {
  const store = setup(t)
  const calls = []
  t.mock.method(threadApi, 'getThreads', async (_agentId, _limit, _after, { isPinned }) => {
    calls.push(isPinned === true ? '置顶' : '首页')
    return { data: [], has_more: false }
  })
  const held = Promise.withResolvers()
  const pending = store.withThreadListUpdate(() => held.promise)
  let visible = true
  const refresh = store.syncThreadStatuses(null, () => visible)
  const manual = store.loadThreads()
  visible = false
  held.resolve()
  await Promise.all([pending, refresh, manual])
  assert.deepEqual(calls, ['首页', '置顶'])
  assert.equal(store.hasLoadedThreads, true)
})

test('条件刷新逐页复用置顶游标，变化页更新侧栏且换账号后不发旧 ETag', async (t) => {
  const store = setup(t)
  const user = useUserStore()
  const calls = []
  let refreshed = false
  let heldNormal
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const params = new URL(url, 'http://local.test').searchParams
    const after = params.get('after')
    const pinned = params.get('is_pinned') === 'true'
    const id = pinned ? after ? 'old-pin' : 'pin-boundary' : 'normal'
    const status = refreshed && id === 'old-pin' ? 'completed' : 'idle'
    const etag = `W/"${id}-${status}"`
    const sent = options.headers['If-None-Match']
    calls.push([options.headers.Authorization, id, sent])
    if (heldNormal && id === 'normal' && options.headers.Authorization === 'Bearer user-a') {
      heldNormal.started.resolve()
      await heldNormal.finish.promise
    }
    if (sent === etag) return new Response(null, { status: 304, headers: { ETag: etag } })
    return Response.json({
      data: [{
        id, status, yuxi: { is_pinned: pinned, title: status === 'completed' ? '完成' : '初始', tool_approval_mode: 'ask' }
      }],
      has_more: pinned && !after,
      last_id: id
    }, { headers: { ETag: etag } })
  })

  user.applySession({ access_token: 'user-a' })
  await store.loadThreads()
  assert.deepEqual(store.threads.map(thread => thread.id), ['normal', 'pin-boundary', 'old-pin'])
  assert.ok(calls.every(call => call[2] === undefined))
  // 模拟编辑器对审批模式的乐观更新，分页快照仍须代表 ETag 对应的服务端正文。
  store.threads.find(thread => thread.id === 'normal').yuxi.tool_approval_mode = 'always_trust'

  // 首页在途时收起侧栏，放弃后续置顶页。下次刷新仍应带上旧置顶页的 ETag。
  calls.length = 0
  let visible = true
  heldNormal = { started: Promise.withResolvers(), finish: Promise.withResolvers() }
  const interrupted = store.syncThreadStatuses(null, () => visible)
  await heldNormal.started.promise
  visible = false
  heldNormal.finish.resolve()
  await interrupted
  heldNormal = null
  assert.deepEqual(calls.map(([, id]) => id), ['normal', 'pin-boundary'])
  assert.equal(store.threads.find(thread => thread.id === 'normal').yuxi.tool_approval_mode, 'always_trust')

  calls.length = 0
  refreshed = true
  await store.syncThreadStatuses()
  assert.deepEqual(calls.map(call => call.slice(1)), [
    ['normal', 'W/"normal-idle"'],
    ['pin-boundary', 'W/"pin-boundary-idle"'],
    ['old-pin', 'W/"old-pin-idle"']
  ])
  assert.equal(store.threads.find(thread => thread.id === 'old-pin').yuxi.title, '完成')
  assert.equal(store.threads.find(thread => thread.id === 'normal').yuxi.tool_approval_mode, 'ask')

  calls.length = 0
  heldNormal = { started: Promise.withResolvers(), finish: Promise.withResolvers() }
  const oldRefresh = store.syncThreadStatuses()
  await heldNormal.started.promise
  user.applySession({ access_token: 'user-b' })
  const newLoad = store.loadThreads()
  heldNormal.finish.resolve()
  await Promise.all([oldRefresh, newLoad])
  assert.deepEqual(calls.filter(([auth]) => auth === 'Bearer user-a').map(call => call[1]), ['normal', 'pin-boundary'])
  const newCalls = calls.filter(([auth]) => auth === 'Bearer user-b')
  assert.equal(newCalls.length, 3)
  assert.ok(newCalls.every(([, , etag]) => etag === undefined))
})
