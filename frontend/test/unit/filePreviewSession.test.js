import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { effectScope, ref } from 'vue'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createTestServer } from '../helpers/createTestServer.js'

let server, useFilePreviewSession, useUserStore, readFilePreview
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true } })
  ;({ useFilePreviewSession, readFilePreview } = await server.ssrLoadModule('/src/modules/workspace/index.js'))
  ;({ useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js'))
})
after(async () => { await server.close(); delete globalThis.localStorage })

function setup(t) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const threadId = ref('a')
  const scope = effectScope()
  const revoked = []
  globalThis.window = { URL: { revokeObjectURL: (url) => revoked.push(url) } }
  const session = scope.run(() => useFilePreviewSession(threadId))
  t.after(() => { scope.stop(); disposePinia(pinia); delete globalThis.window })
  return { session, threadId, scope, revoked, user: useUserStore() }
}

test('删除只关闭对应 Thread 的目录子项，同路径的个人空间和成员产物保留', (t) => {
  const { session, revoked } = setup(t)
  for (const path of ['/folder/a.pdf', '/folder-next/a.pdf']) session.open({ path, workdir: true })
  session.open({ path: '/folder/a.pdf', workspace: true })
  session.open({ path: '/folder/a.pdf' }, 'b')
  for (const key of ['a:/folder/a.pdf', 'workspace:/folder/a.pdf', 'a:/folder-next/a.pdf', 'b:/folder/a.pdf'])
    session.cache.set(key, { status: 'ready', file: { previewUrl: `blob:${key}` } })
  assert.deepEqual(session.closePath('/folder/', 'a'), ['a:/folder/a.pdf'])
  const expected = ['a:/folder-next/a.pdf', 'b:/folder/a.pdf', 'workspace:/folder/a.pdf']
  assert.deepEqual(session.tabs.value.map((tab) => tab.key).sort(), expected)
  assert.deepEqual([...session.cache.keys()].sort(), expected)
  assert.deepEqual(revoked, ['blob:a:/folder/a.pdf'])
})

test('迟到的预览不能淘汰当前文件，十二项上限包含当前文件', async (t) => {
  const { session, revoked } = setup(t)
  let activeKey = 'a:/0'
  const getActiveKey = () => activeKey
  const pending = Array.from({ length: 12 }, () => Promise.withResolvers())
  const reads = pending.map((request, i) => readFilePreview(session.cache, 'a:/' + i, () => request.promise, getActiveKey))

  activeKey = 'a:/reading'
  await readFilePreview(session.cache, activeKey, async () => ({ previewUrl: 'blob:reading' }), getActiveKey)
  for (const [i, result] of pending.entries()) {
    result.resolve({ previewUrl: 'blob:' + i })
    await reads[i]
  }
  assert.equal(session.cache.size, 12)
  assert.ok(session.cache.has(activeKey))
  assert.deepEqual(revoked, ['blob:0'])
})

for (const boundary of ['thread', 'identity', 'relogin', 'dispose', 'close']) {
  test(`${boundary}释放后迟到预览不能回填缓存，并回收新生成的对象URL`, async (t) => {
    const { session, threadId, scope, user, revoked } = setup(t)
    if (boundary === 'relogin') user.applySession({ access_token: 'another-user' })
    session.open({ path: '/pending.pdf' })
    session.cache.set('workspace:/ready.pdf', { status: 'ready', file: { previewUrl: 'blob:ready' } })
    const load = Promise.withResolvers()
    const result = readFilePreview(session.cache, 'a:/pending.pdf', () => load.promise, () => null)
    if (boundary === 'thread') threadId.value = 'b'
    else if (boundary === 'identity' || boundary === 'relogin') {
      user.applySession({ access_token: 'another-user' })
    }
    else if (boundary === 'dispose') scope.stop()
    else session.close('a:/pending.pdf')
    assert.equal(session.tabs.value.length, 0)
    load.resolve({ previewUrl: 'blob:late' })
    assert.equal(await result, null)
    assert.equal(session.cache.has('a:/pending.pdf'), false)
    assert.equal(revoked.includes('blob:late'), true)
    assert.equal(revoked.includes('blob:ready'), boundary !== 'close')
  })
}
