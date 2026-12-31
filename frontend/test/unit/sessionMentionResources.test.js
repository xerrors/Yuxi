import assert from 'node:assert/strict'
import test from 'node:test'
import { effectScope, ref } from 'vue'
import { createPinia, disposePinia, storeToRefs } from 'pinia'
import { message } from 'ant-design-vue'
import { setImmediate } from 'node:timers/promises'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'

/** 让请求和响应顺序由用例控制，验证真实组合函数的目录归属。 */
async function respond(request, data) {
  request.resolve(Response.json(data))
  await setImmediate()
}

test('资源提及隔离会话和登录身份，草稿回退，隐藏和卸载取消请求', async (t) => {
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  globalThis.localStorage = { getItem: () => null, setItem() {} }
  t.after(() => { delete globalThis.localStorage })
  const scope = effectScope()
  const requests = []
  const connectors = []
  const pinia = createPinia()
  try {
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    const user = useUserStore(pinia)
    user.applySession({ access_token: 'test-token', role: 'admin', department_id: 1 })
    const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
    configureApiAuth({ getToken: () => user.token })
    t.mock.method(globalThis, 'fetch', (url, options) => new Promise((resolve) => {
      const queue = url.includes('mcp-servers') ? connectors : requests
      queue.push({ url, signal: options.signal, token: new Headers(options.headers).get('authorization'), resolve })
    }))
    const { useSessionMentionResources } = await server.ssrLoadModule(
      '/src/modules/session/model/useSessionMentionResources.js'
    )
    const thread = ref(null)
    const active = ref(true)
    const { sessionResources: resources, mcpServers } = scope.run(() =>
      useSessionMentionResources(thread, active, storeToRefs(user).accessIdentity)
    )
    assert.equal(resources.value, null)
    thread.value = 'first'
    await setImmediate()
    assert.deepEqual(resources.value, {})
    assert.equal(new URL(requests[0].url, 'http://localhost').searchParams.get('thread_id'), 'first')
    thread.value = 'second'
    await setImmediate()
    assert.equal(requests[0].signal.aborted, true)
    assert.equal(connectors.length, 1, '切换会话不重查账号连接器')
    assert.equal(new URL(connectors[0].url, 'http://localhost').searchParams.get('direct_only'), 'true')
    await respond(requests[1], { plugins: [{ key: 'abridge', name: 'aBridge 设备' }] })
    await respond(requests[0], { skills: [{ key: 'stale', name: '旧会话 Skill' }] })
    assert.deepEqual(resources.value, { plugins: [{ key: 'abridge', name: 'aBridge 设备' }] })
    active.value = false
    assert.deepEqual(resources.value, {})
    assert.equal(requests.length, 2)
    assert.equal(connectors[0].signal.aborted, true)
    active.value = true
    await setImmediate()
    const allowed = { data: [{ slug: 'storage', available: true }] }
    await respond(connectors[1], allowed)
    assert.deepEqual(mcpServers.value, allowed.data)
    user.applySession({ access_token: 'next-test-token', role: 'admin', department_id: 1 })
    assert.deepEqual(resources.value, {})
    assert.deepEqual(mcpServers.value, [])
    assert.equal(requests[2].signal.aborted, true)
    await setImmediate()
    assert.equal(requests[3].token, 'Bearer next-test-token')
    assert.equal(new URL(requests[3].url, 'http://localhost').searchParams.get('thread_id'), 'second')
    await respond(requests[2], { knowledges: [{ key: 'previous-account' }] })
    assert.deepEqual(resources.value, {})
    assert.equal(connectors[2].token, 'Bearer next-test-token')
    await respond(connectors[2], { data: [] })
    await respond(connectors[0], allowed)
    assert.deepEqual(mcpServers.value, [], '旧账户连接器迟到不能覆盖新账户目录')
    await respond(requests[3], { skills: [{ key: 'admin' }] })
    assert.equal(resources.value.skills[0].key, 'admin')
    await refreshProfile(server, user, { role: 'user', department_id: 2 })
    assert.deepEqual(resources.value, {})
    await setImmediate()
    assert.equal(requests.length, 5, '同时更新角色和部门只刷新一次')
    assert.equal(connectors.length, 4)
    await respond(connectors[3], allowed)
    await refreshProfile(server, user, { department_id: 3 })
    assert.deepEqual(mcpServers.value, [])
    assert.equal(requests[4].signal.aborted, true)
    await setImmediate()
    scope.stop()
    assert.equal(requests[5].signal.aborted, true)
    assert.equal(connectors[4].signal.aborted, true)
    await respond(requests[5], { knowledges: [{ key: 'late' }] })
    await respond(connectors[4], allowed)
    assert.deepEqual(resources.value, {})
    assert.deepEqual(mcpServers.value, [])
  } finally {
    scope.stop()
    disposePinia(pinia)
    await server.close()
  }
})

test('资源目录失败显示错误并保持空列表，回到新会话恢复 Agent 目录', async (t) => {
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  const scope = effectScope()
  try {
    const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
    const errors = []
    configureApiAuth({ getToken: () => 'test-token' })
    t.mock.method(message, 'error', (text) => errors.push(text))
    t.mock.method(console, 'error', () => {})
    t.mock.method(globalThis, 'fetch', async (url) => url.includes('mcp-servers')
      ? Response.json({ data: [] }) : Response.json({}, { status: 503 }))
    const { useSessionMentionResources } = await server.ssrLoadModule(
      '/src/modules/session/model/useSessionMentionResources.js'
    )
    const thread = ref('existing')
    const { sessionResources: resources } = scope.run(() =>
      useSessionMentionResources(thread, ref(true), ref({ token: 'test-token' }))
    )
    await setImmediate()
    assert.deepEqual(resources.value, {})
    assert.equal(errors.length, 1)
    thread.value = null
    assert.equal(resources.value, null)
  } finally {
    scope.stop()
    await server.close()
  }
})
