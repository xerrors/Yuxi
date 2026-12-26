import assert from 'node:assert/strict'
import test from 'node:test'
import { createRenderer, h, ssrContextKey, toRaw } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

/** 装配完整投递表单，仅替换 HTTP 边界并观察真实响应式草稿。 */
async function mountDebugForm(t) {
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  let app
  t.after(async () => {
    app?.unmount()
    await server.close()
  })
  const { agentApi } = await server.ssrLoadModule('/src/apis/agent_api.js')
  const { default: component } = await server.ssrLoadModule('/src/modules/settings/ui/AssistantInboxDebug.vue')
  const renderer = createRenderer({
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
    insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
    parentNode: () => null, nextSibling: () => null
  })
  app = renderer.createApp({ ...component, render: () => h('div') })
  app.provide(ssrContextKey, { modules: new Set() })
  app.mount({})
  return { state: toRaw(app._instance.setupState), agentApi }
}

test('Unicode 上限的草稿重试复用身份，修改任一字段后生成新的 UUIDv4', async (t) => {
  const { state, agentApi } = await mountDebugForm(t)
  const requests = []
  const getRandomValues = crypto.getRandomValues.bind(crypto)
  t.mock.getter(globalThis, 'crypto', () => ({ getRandomValues }))
  t.mock.method(agentApi, 'submitAssistantInboxDebug', async payload => {
    requests.push(payload)
    if (requests.length <= 3) throw new Error('连接中断')
    return { inbox_id: 'accepted' }
  })
  const draft = { title: ` ${'𠮷'.repeat(160)} `, content: `\n${'📨'.repeat(12000)}\n` }
  Object.assign(state.form, draft)
  await state.submitEvent()
  assert.equal(state.submitError.value, '连接中断')
  await state.submitEvent()
  assert.deepEqual(requests[1], requests[0])
  assert.deepEqual([requests[0].title, requests[0].content], [draft.title, draft.content])
  state.form.content = '新内容'
  await state.submitEvent()
  state.form.title = '新标题'
  await state.submitEvent()
  const ids = new Set(requests.map(request => request.request_id))
  assert.equal(ids.size, 3)
  for (const id of ids) assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
  assert.equal(state.accepted.value, true)
  assert.deepEqual(state.form, { title: '', content: '' })
})

test('无效字段获得焦点并随输入纠正，等待响应时重复提交只投递一次', async (t) => {
  const { state, agentApi } = await mountDebugForm(t)
  const response = Promise.withResolvers()
  const submit = t.mock.method(agentApi, 'submitAssistantInboxDebug', () => response.promise)
  const titleFocus = t.mock.fn(), contentFocus = t.mock.fn()
  state.titleInput.value = { focus: titleFocus }
  state.contentInput.value = { focus: contentFocus }

  Object.assign(state.form, { title: ' ', content: ' ' })
  await state.submitEvent()
  assert.equal(titleFocus.mock.callCount(), 1)
  assert.deepEqual(state.errors, { title: '请输入事件标题。', content: '请输入事件内容。' })
  Object.assign(state.form, { title: '事件', content: '📨'.repeat(12001) })
  await state.submitEvent()
  assert.equal(contentFocus.mock.callCount(), 1)
  assert.deepEqual(state.errors, { title: '', content: '事件内容不能超过 12000 字。' })
  assert.equal(submit.mock.callCount(), 0)

  state.form.content = '已纠正'
  assert.equal(state.errors.content, '')
  const pending = state.submitEvent()
  await state.submitEvent()
  assert.equal(submit.mock.callCount(), 1)
  assert.equal(state.accepted.value, false)
  response.resolve({ inbox_id: 'accepted' })
  await pending
  assert.equal(state.accepted.value, true)
})
