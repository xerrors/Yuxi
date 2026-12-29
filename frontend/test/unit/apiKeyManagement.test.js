import assert from 'node:assert/strict'
import test from 'node:test'
import { message } from 'ant-design-vue'
import { createRenderer, nextTick, ssrContextKey, toRaw } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

async function setup(t) {
  const server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  t.after(() => server.close())
  const { apikeyApi } = await server.ssrLoadModule('/src/apis/apikey_api.js')
  const { default: panel } = await server.ssrLoadModule('/src/modules/settings/ui/ApiKeyManagementComponent.vue')
  const notice = t.mock.method(message, 'success', () => {})
  const list = t.mock.method(apikeyApi, 'list', async () => ({ api_keys: [] }))
  const saved = new Map()
  globalThis.sessionStorage = {
    getItem: key => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key)
  }
  t.after(() => { delete globalThis.sessionStorage })
  // 保留真实挂载和卸载钩子，列表、表单和回执共用同一个组件实例。
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  function mount() {
    const app = renderer.createApp({ ...panel, render: () => null })
    app.provide(ssrContextKey, { modules: new Set() })
    app.mount({})
    t.after(() => { if (app._instance) app.unmount() })
    return { state: toRaw(app._instance.setupState), unmount: () => app.unmount() }
  }
  return { apikeyApi, mount, notice, list, saved }
}

test('API Key 列表刷新失败只显示错误，重试成功后恢复列表并提示成功', async (t) => {
  const { mount, list, notice } = await setup(t)
  const { state } = mount()
  await nextTick()
  const keys = [{ id: 1, name: '测试项' }]
  list.mock.mockImplementationOnce(async () => { throw new Error('请求超时') })
  await state.handleRefresh()
  assert.equal(state.error.value, '请求超时')
  assert.equal(notice.mock.callCount(), 0)

  list.mock.mockImplementationOnce(async () => ({ api_keys: keys }))
  await state.handleRefresh()
  assert.equal(state.error.value, null)
  assert.deepEqual(state.apiKeys.value, keys)
  assert.equal(notice.mock.callCount(), 1)
})

test('API Key 刷新先完成时，迟到的初次加载不能覆盖新列表', async (t) => {
  const { mount, list } = await setup(t)
  const first = Promise.withResolvers()
  const latest = [{ id: 2, name: '新条目' }]
  list.mock.mockImplementationOnce(() => first.promise)
  const { state } = mount()
  list.mock.mockImplementationOnce(async () => ({ api_keys: latest }))
  await state.handleRefresh()
  first.resolve({ api_keys: [] })
  await nextTick()
  assert.deepEqual(state.apiKeys.value, latest)
})

test('创建 API Key 等待响应和展示密钥期间不能发起第二次创建', async (t) => {
  const { apikeyApi, mount, saved } = await setup(t)
  const { state } = mount()
  const pending = Promise.withResolvers()
  const create = t.mock.method(apikeyApi, 'create', () => pending.promise)
  state.openForm()
  const draft = state.form.value
  draft.name = '测试项'
  const submitting = state.submitForm()
  state.openForm()
  assert.equal(state.form.value, draft)
  await state.submitForm()
  assert.equal(create.mock.callCount(), 1)
  assert.deepEqual([...saved.values()], [draft.requestId])
  pending.resolve({ secret: 'fixture-result' })
  await submitting
  assert.equal(state.createdSecret.value, 'fixture-result')
  assert.equal(saved.size, 0)
  state.openForm()
  assert.equal(state.form.value.open, false)
  state.createdSecret.value = ''
  state.openForm()
  assert.equal(state.form.value.open, true)
  assert.notEqual(state.form.value.requestId, draft.requestId)
})

test('离开设置后才收到密钥，保留请求编号供下次重试', async (t) => {
  const { apikeyApi, mount, list, saved } = await setup(t)
  const pending = Promise.withResolvers()
  const create = t.mock.method(apikeyApi, 'create', () => pending.promise)
  const first = mount()
  first.state.openForm()
  first.state.form.value.name = '测试项'
  const submitting = first.state.submitForm()
  const request = create.mock.calls[0].arguments[0]
  first.unmount()
  pending.resolve({ secret: 'fixture-result' })
  await submitting
  assert.equal(first.state.createdSecret.value, '')
  assert.equal(list.mock.callCount(), 1)
  assert.deepEqual([...saved.values()], [request.request_id])

  const { state } = mount()
  state.openForm()
  state.form.value.name = request.name
  await state.submitForm()
  assert.deepEqual(create.mock.calls[1].arguments[0], request)
  assert.equal(state.createdSecret.value, 'fixture-result')
  assert.equal(saved.size, 0)
})
