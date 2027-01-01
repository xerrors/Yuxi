import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'
import { createPinia, disposePinia, setActivePinia } from 'pinia'

let server, api, useStore
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  ;({ agentApi: api } = await server.ssrLoadModule('/src/apis/index.js'))
  ;({ useTurnReferencesStore: useStore } = await server.ssrLoadModule(
    '/src/modules/session/model/turnReferences.js'
  ))
})
after(async () => {
  await server?.close()
  delete globalThis.localStorage
})

function setup(t) {
  const pinia = createPinia()
  setActivePinia(pinia)
  t.after(() => disposePinia(pinia))
  return useStore()
}

test('来源读取失败可重试，持久结果刷新后恢复', async (t) => {
  const store = setup(t)
  const saved = { citations: [{ source_id: 's1' }], sources: [{ id: 's1' }] }
  t.mock.method(api, 'getTurnReferences', async () => { throw new Error('读取失败') })
  await store.load('thread-a', 'turn-a')
  assert.equal(store.getEntry('thread-a', 'turn-a').loaded, false)
  assert.equal(store.getEntry('thread-a', 'turn-a').error, '读取失败')
  t.mock.method(api, 'getTurnReferences', async () => ({ available: true, sources: saved.sources, references: saved }))
  await store.load('thread-a', 'turn-a')
  assert.deepEqual(store.getEntry('thread-a', 'turn-a').references, saved)
  assert.equal(store.getEntry('thread-a', 'turn-a').error, '')
})

test('切换会话期间的晚到标注结果仍写入原 Turn', async (t) => {
  const store = setup(t)
  let complete
  t.mock.method(api, 'annotateTurnReferences', () => new Promise((resolve) => { complete = resolve }))
  const pending = store.annotate('thread-a', 'turn-a')
  const next = store.getEntry('thread-b', 'turn-b')
  assert.equal(store.getEntry('thread-a', 'turn-a').annotating, true)
  const saved = { citations: [], sources: [] }
  complete(saved)
  await pending
  assert.deepEqual(store.getEntry('thread-a', 'turn-a').references, saved)
  assert.equal(next.references, null)
  assert.equal(next.annotating, false)
})

test('标注首次返回知识摘录时也要复查共享，撤权后只显示网页', async (t) => {
  const store = setup(t)
  const web = { id: 'w', kind: 'web', title: '网页' }
  const kb = { id: 'k', kind: 'knowledge', content: '新共享的摘录' }
  const read = t.mock.method(api, 'getTurnReferences', async () => ({
    available: true, sources: [web], references: null
  }))
  t.mock.method(api, 'annotateTurnReferences', async () => ({
    sources: [web, kb], citations: [{ source_id: 'k' }]
  }))
  await store.load('thread', 'turn')
  await store.annotate('thread', 'turn')
  const entry = store.getEntry('thread', 'turn')
  assert.equal(entry.references.citations[0].source_id, 'k')
  const refresh = store.load('thread', 'turn', { refreshKnowledge: true })
  assert.equal(read.mock.callCount(), 2)
  assert.equal(entry.references, null)
  await refresh
  assert.equal(entry.references, null)
  assert.deepEqual(entry.sources, [web])
})

test('首读只有网页，重开来源后迟到的标注不能带回新撤权的知识库', async (t) => {
  const store = setup(t)
  const web = { id: 'w', kind: 'web', title: '网页' }
  const kb = { id: 'k', kind: 'knowledge', content: '撤权前的摘录' }
  const pending = Promise.withResolvers()
  t.mock.method(api, 'annotateTurnReferences', () => pending.promise)
  let current = { available: true, sources: [web], references: null }
  t.mock.method(api, 'getTurnReferences', async () => current)
  const open = () => store.load('thread', 'turn', { refreshKnowledge: true })
  await store.load('thread', 'turn')
  const submission = store.annotate('thread', 'turn')
  await open()
  const allowed = { sources: [web], citations: [] }
  current = { available: true, sources: [web], references: allowed }
  pending.resolve({ sources: [kb, web], citations: [{ source_id: 'k' }] })
  await submission
  const entry = store.getEntry('thread', 'turn')
  assert.deepEqual(entry.sources, [web])
  assert.deepEqual(entry.references, allowed)
  assert.equal(entry.annotating, false)
  current = { available: true, sources: [web, kb], references: allowed }
  await open()
  assert.deepEqual(entry.sources, [web, kb])
})

function controlReads(t) {
  const reads = []
  t.mock.method(api, 'getTurnReferences', () => {
    const request = Promise.withResolvers()
    reads.push(request)
    return request.promise
  })
  return reads
}

for (const phase of ['首读', '复查']) {
  test(`${phase}未完成时关闭再打开，旧响应不能恢复已撤权来源`, async (t) => {
    const store = setup(t)
    const reads = controlReads(t)
    const kb = { id: 'k', kind: 'knowledge', content: '旧摘录' }
    const previous = { available: true, sources: [kb], references: { sources: [kb], citations: [] } }
    const initial = store.load('thread', 'turn')
    if (phase === '复查') {
      reads[0].resolve(previous)
      await initial
    }
    const open = () => store.load('thread', 'turn', { refreshKnowledge: true })
    const opening = open()
    const reopened = open()
    const count = phase === '首读' ? 1 : 2
    assert.equal(reads.length, count)
    reads.at(-1).resolve(previous)
    await Promise.resolve()
    const entry = store.getEntry('thread', 'turn')
    assert.equal(entry.references, null)
    assert.deepEqual(entry.sources, [])
    assert.equal(reads.length, count + 1)
    reads.at(-1).resolve({ available: false, sources: [], references: null })
    await Promise.all([initial, opening, reopened])
    assert.equal(entry.references, null)
    assert.deepEqual(entry.sources, [])
    assert.equal(entry.loading, false)
  })
}

test('换部门清空旧引用，迟到的读取和标注不影响当前权限下的同轮请求', async (t) => {
  const store = setup(t)
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js')
  const user = useUserStore()
  user.applySession({ access_token: 'test', role: 'user', department_id: 1 })
  const reads = controlReads(t)
  const annotation = Promise.withResolvers()
  t.mock.method(api, 'annotateTurnReferences', () => annotation.promise)
  const previousRead = store.load('thread', 'turn')
  const previousAnnotation = store.annotate('thread', 'turn')
  await refreshProfile(server, user, { department_id: 2 })
  const currentRead = store.load('thread', 'turn')
  assert.equal(reads.length, 2)
  const revoked = { kind: 'knowledge', kb_id: 'old', content: '旧库摘录' }
  reads[0].resolve({ sources: [revoked] })
  annotation.resolve({ citations: [], sources: [revoked] })
  await Promise.all([previousRead, previousAnnotation])
  const current = store.getEntry('thread', 'turn')
  assert.deepEqual(current.sources, [])
  assert.equal(current.references, null)
  const secondView = store.load('thread', 'turn')
  assert.equal(reads.length, 2)
  const web = { kind: 'web', title: '网页' }
  reads[1].resolve({ sources: [web] })
  await Promise.all([currentRead, secondView])
  assert.deepEqual(current.sources, [web])
  await refreshProfile(server, user, { role: 'admin' })
  assert.equal(store.getEntry('thread', 'turn').loaded, false)
})

test('标注失败保留可重试入口，空匹配是有效的持久结果', async (t) => {
  const store = setup(t)
  t.mock.method(api, 'annotateTurnReferences', async () => { throw new Error('模型返回无效结果') })
  await store.annotate('thread-a', 'turn-a')
  const entry = store.getEntry('thread-a', 'turn-a')
  assert.equal(entry.annotating, false)
  assert.equal(entry.references, null)
  assert.equal(entry.error, '模型返回无效结果')
  t.mock.method(api, 'annotateTurnReferences', async () => ({ citations: [], sources: [] }))
  await store.annotate('thread-a', 'turn-a')
  assert.deepEqual(entry.references.citations, [])
  assert.equal(entry.error, '')
})
