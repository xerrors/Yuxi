import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { setImmediate } from 'node:timers'
import { createTestServer } from '../helpers/createTestServer.js'
import { createSSRApp, effectScope, h, nextTick, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
let server, agentApi, useSessionCooperation, CooperationTree
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} }
  server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  ;({ agentApi } = await server.ssrLoadModule('/src/apis/index.js'))
  ;({ useSessionCooperation } = await server.ssrLoadModule(
    '/src/modules/session/model/useSessionCooperation.js'
  ))
  ;({ default: CooperationTree } = await server.ssrLoadModule(
    '/src/modules/session/ui/CooperationTree.vue'
  ))
})
after(async () => {
  await server?.close()
  delete globalThis.localStorage
})
const settle = async () => {
  await nextTick()
  await new Promise((resolve) => setImmediate(resolve))
}
function setup(t, get) {
  const original = agentApi.getCooperationSummary
  agentApi.getCooperationSummary = get
  const scope = effectScope(),
    threadId = ref('root'),
    enabled = ref(true)
  const observed = scope.run(() => useSessionCooperation({ threadId, enabled }))
  t.after(() => {
    scope.stop()
    agentApi.getCooperationSummary = original
  })
  return { scope, threadId, enabled, observed }
}
const response = (sessions) => ({ sessions })
test('切换会话后旧查询不能覆盖新树，已完成成员来自持久状态', async (t) => {
  let resolveOld
  const h = setup(t, (id) =>
    id === 'root'
      ? new Promise((resolve) => {
          resolveOld = resolve
        })
      : Promise.resolve(response([{ session_id: 'new', turn_status: 'completed' }]))
  )
  h.threadId.value = 'new'
  await settle()
  resolveOld(response([{ session_id: 'old', turn_status: 'failed' }]))
  await settle()
  assert.equal(h.observed.sessions.value[0].session_id, 'new')
  assert.equal(h.observed.sessions.value[0].turn_status, 'completed')
})
test('故障保留最近已知树并显示重试错误，重试后读取新状态', async (t) => {
  let offline = false
  const h = setup(t, async () => {
    if (offline) throw new Error('offline')
    return response([{ session_id: 'child', waiting_for: 'approval' }])
  })
  await settle()
  offline = true
  await h.observed.refresh()
  assert.equal(h.observed.error.value, 'offline')
  assert.equal(h.observed.sessions.value[0].waiting_for, 'approval')
  offline = false
  await h.observed.refresh()
  assert.equal(h.observed.error.value, '')
})

test('会话失活保留协作列表，重新激活读取新状态且拒绝迟到结果', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  let resolveLate,
    requests = 0
  const h = setup(t, async () => {
    requests += 1
    if (requests === 2)
      return new Promise((resolve) => {
        resolveLate = resolve
      })
    return response([{ session_id: 'child', turn_status: requests > 2 ? 'completed' : 'running' }])
  })
  await settle()
  const pending = h.observed.refresh()
  h.enabled.value = false
  await settle()
  assert.equal(h.observed.sessions.value[0].turn_status, 'running')
  resolveLate(response([{ session_id: 'late' }]))
  await pending
  assert.equal(h.observed.sessions.value[0].session_id, 'child')
  t.mock.timers.tick(5900)
  assert.equal(requests, 2)
  h.enabled.value = true
  await settle()
  assert.equal(h.observed.sessions.value[0].turn_status, 'completed')
  // 恢复时立即读取一次，旧计时器即使临近触发也不能再查一次。
  t.mock.timers.tick(100)
  assert.equal(requests, 3)
  t.mock.timers.tick(2900)
  assert.equal(requests, 4)
})
test('关闭页面后定时器和在途结果都不能继续回写', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  let resolveRequest,
    requests = 0
  const h = setup(t, () => {
    requests += 1
    return new Promise((resolve) => {
      resolveRequest = resolve
    })
  })
  h.scope.stop()
  resolveRequest(response([{ session_id: 'late' }]))
  await settle()
  t.mock.timers.tick(9000)
  await settle()
  assert.equal(requests, 1)
  assert.deepEqual(h.observed.sessions.value, [])
})

test('普通 HTTP 环境没有 randomUUID 时仍能投递整树停止和继续', async (t) => {
  const originalCrypto = Object.getOwnPropertyDescriptor(globalThis, 'crypto')
  Object.defineProperty(globalThis, 'crypto', { configurable: true, value: {} })
  const originalControl = agentApi.controlSessionTree
  const calls = []
  agentApi.controlSessionTree = async (...args) => calls.push(args)
  t.after(() => {
    agentApi.controlSessionTree = originalControl
    if (originalCrypto) Object.defineProperty(globalThis, 'crypto', originalCrypto)
    else delete globalThis.crypto
  })
  let state
  await renderToString(
    createSSRApp({
      setup() {
        state = CooperationTree.setup(
          { currentId: 'root', sessions: [], error: '' },
          { expose() {}, emit() {} }
        )
        return () => h('div')
      }
    })
  )
  await state.control(true)
  await state.control(false)
  assert.deepEqual(
    calls.map(([id, stopped]) => [id, stopped]),
    [
      ['root', true],
      ['root', false]
    ]
  )
  assert.ok(calls.every(([, , key]) => typeof key === 'string' && key.length > 0))
  assert.notEqual(calls[0][2], calls[1][2])
})

test('活跃轮次和未暂停的排队输入允许停止，暂停后不重复停止', async () => {
  const sessions = ref([{ turn_status: 'running' }])
  let state
  await renderToString(createSSRApp({
    setup() {
      state = CooperationTree.setup({ get sessions() { return sessions.value } }, { expose() {}, emit() {} })
      return () => h('div')
    }
  }))
  assert.equal(state.hasStoppableWork.value, true)
  sessions.value = [{ turn_status: 'completed', has_pending_input: true, queue_paused: false }]
  assert.equal(state.hasStoppableWork.value, true)
  sessions.value[0].queue_paused = true
  assert.equal(state.hasStoppableWork.value, false)
})

test('每次刷新只请求一次完整协作摘要，超过百项的成员全部保留', async (t) => {
  const calls = []
  const sessions = Array.from({ length: 107 }, (_, i) => ({
    session_id: `member-${i}`,
    turn_status: i === 106 ? 'running' : 'completed'
  }))
  const h = setup(t, async (...args) => {
    calls.push(args)
    return response(sessions)
  })
  await settle()
  assert.deepEqual(calls, [['root']])
  assert.deepEqual(h.observed.sessions.value, sessions)
  await h.observed.refresh()
  assert.deepEqual(calls, [['root'], ['root']])
  assert.equal(h.observed.sessions.value.at(-1).turn_status, 'running')
})
