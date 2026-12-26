import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import { KeepAlive, createRenderer, h, nextTick, ref, ssrContextKey, toRaw } from 'vue'
import { createPinia, disposePinia, getActivePinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createTestServer } from '../helpers/createTestServer.js'
import { mountSessionWorkspace } from '../helpers/sessionWorkspace.js'

/** 装配完整设置组件，只替换外部 API 和子页面。 */
async function mountAssistant(t, modelAvailable = true, readMemory = async () => ({ enable_memory: true }), inbox = false) {
  const pinia = createPinia()
  const originalDocument = globalThis.document
  const originalStorage = globalThis.localStorage
  let app
  const server = await createTestServer({
    server: { middlewareMode: true, hmr: false },
    plugins: [{
      name: 'assistant-settings-children', enforce: 'pre',
      resolveId(id, importer) {
        if (importer?.endsWith('/agents/ui/Assistant.vue') && id.endsWith('.vue')) return '\0assistant-settings-child'
      },
      load(id) { if (id === '\0assistant-settings-child') return 'export default { render: () => null }' }
    }]
  })
  t.after(async () => {
    app?.unmount()
    disposePinia(pinia)
    await server.close()
    if (originalDocument === undefined) delete globalThis.document
    else globalThis.document = originalDocument
    if (originalStorage === undefined) delete globalThis.localStorage
    else globalThis.localStorage = originalStorage
  })
  const { agentApi } = await server.ssrLoadModule('/src/apis/agent_api.js')
  const result = { assistant: { id: 'assistant', thread_id: 'thread', agent_id: 'agent',
    name: '助理', can_manage: true, icon: '', system_prompt: '' }, model_available: modelAvailable }
  t.mock.method(agentApi, 'getAssistant', async () => structuredClone(result))
  t.mock.method(agentApi, 'getAssistantSettings', async () => ({
    context: { model: 'fixture:original' },
    configurable_items: { model: { kind: 'llm' }, plugins: { kind: 'plugins', type: 'list', default: ['scheduled-tasks'] } }
  }))
  const { userConfigApi } = await server.ssrLoadModule('/src/apis/user_config_api.js')
  t.mock.method(userConfigApi, 'get', readMemory)
  const component = (await server.ssrLoadModule(inbox ? '/src/modules/agents/ui/AssistantInboxList.vue' : '/src/modules/agents/ui/Assistant.vue')).default
  globalThis.document = { addEventListener() {}, removeEventListener() {} }
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const renderer = createRenderer({
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
    insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
    parentNode: () => null, nextSibling: () => null
  })
  const active = ref(true), child = ref()
  const subject = { ...component, render: () => h('div') }
  app = renderer.createApp({ render: () => h(KeepAlive, null, { default: () => active.value ? h(subject, { ref: child }) : h('div') }) })
  app.provide(ssrContextKey, { modules: new Set() })
  app.use(pinia)
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/assistant', name: 'AgentManageComp', component: { render: () => null } },
    { path: '/agent', name: 'AgentComp', component: { render: () => null } }
  ] })
  await router.push('/assistant')
  app.use(router)
  app.mount({})
  const state = toRaw(child.value.$.setupState)
  if (inbox) return { state, agentApi }
  state.workspaceRef.value = { closeStatePanel() {}, selectThreadFromRoute: async () => true, openSessionFromRoute: async () => {} }
  await setImmediate()
  const { configApi } = await server.ssrLoadModule('/src/apis/system_api.js')
  return { state, agentApi, result, active, configApi, router, userConfigApi }
}

test('首次 Memory 读取迟于保活返回，仍采用最新关闭状态并保留启用提示', async (t) => {
  const firstRead = Promise.withResolvers()
  const { state, active, agentApi, userConfigApi } = await mountAssistant(t, true, () => firstRead.promise)
  assert.equal(userConfigApi.get.mock.callCount(), 1)
  active.value = false
  await nextTick()
  userConfigApi.get.mock.mockImplementation(async () => ({ enable_memory: false }))
  active.value = true
  await setImmediate()
  firstRead.resolve({ enable_memory: true })
  await setImmediate()
  assert.equal(state.loading.value, false)
  assert.equal(state.memoryRequired.value, true)
  assert.equal(userConfigApi.get.mock.callCount(), 2)
  t.mock.method(userConfigApi, 'update', async () => ({ enable_memory: false }))
  await state.enableMemory()
  assert.equal(state.memoryRequired.value, true)
  assert.equal(agentApi.getAssistant.mock.callCount(), 0)
})

test('选中计划建议等输入区就绪后只追加一次，切走后不再补写', async (t) => {
  const { state, active } = await mountAssistant(t)
  const drafts = []
  const workspace = state.workspaceRef.value
  workspace.appendDraftText = text => drafts.push(text)
  workspace.draftLoading = true
  state.insertScheduleRecommendation('整理日报')
  await nextTick()
  assert.deepEqual(drafts, [])
  workspace.draftLoading = false
  await nextTick()
  assert.deepEqual(drafts, ['整理日报'])

  workspace.draftLoading = true
  state.insertScheduleRecommendation('整理工作记忆')
  active.value = false
  await nextTick()
  workspace.draftLoading = false
  active.value = true
  await setImmediate()
  assert.deepEqual(drafts, ['整理日报'])
})

test('资料保存回执到达后，保活返回的 Memory 关闭状态仍须生效', async (t) => {
  let enabled = true
  const h = await mountAssistant(t, true, async () => ({ enable_memory: enabled }))
  assert.equal(h.userConfigApi.get.mock.callCount(), 1)
  assert.equal(h.agentApi.getAssistant.mock.callCount(), 1)
  h.state.openEditor()
  h.state.form.name = '保留资料草稿'
  const memoryRead = Promise.withResolvers(), saving = Promise.withResolvers()
  t.mock.method(h.agentApi, 'updateAssistant', () => saving.promise)
  const pendingSave = h.state.saveAssistant()
  h.active.value = false
  await nextTick()
  enabled = false
  h.userConfigApi.get.mock.mockImplementationOnce(() => memoryRead.promise)
  h.active.value = true
  await setImmediate()
  saving.resolve({ ...h.result, assistant: { ...h.result.assistant, name: h.state.form.name } })
  await pendingSave
  memoryRead.resolve({ enable_memory: enabled })
  await setImmediate()
  assert.equal(h.state.memoryRequired.value, true)
  assert.equal(h.state.assistant.value.name, '保留资料草稿')
  assert.equal(h.agentApi.getAssistant.mock.callCount(), 1)
})

test('空轨迹初始化不取消首屏已经等待授权解析的待办导航', async (t) => {
  const cleanups = []
  const fixture = { mock: t.mock, after: cleanup => cleanups.push(cleanup) }
  const previousPinia = getActivePinia()
  t.after(async () => {
    for (const cleanup of cleanups.toReversed()) await cleanup()
    setActivePinia(previousPinia)
  })
  const assistant = await mountAssistant(fixture)
  const workspace = await mountSessionWorkspace(fixture, undefined, { root: true, threadId: 'thread', stubChildren: true,
    router: assistant.router, props: { isNewSession: false, assistantMode: true, inlineSessionNavigation: true } })
  let finishInitialization, resolveNavigation
  const initialization = new Promise(resolve => { finishInitialization = resolve })
  assistant.state.workspaceRef.value = {
    selectThreadFromRoute: async () => initialization,
    openSessionFromRoute: workspace.state.openSessionFromRoute
  }
  t.mock.method(workspace.agentApi, 'getSessionNavigation', () => new Promise(resolve => { resolveNavigation = resolve }))
  const applying = assistant.state.applyResult(assistant.result)
  await nextTick()
  const navigating = workspace.state.openCooperationAttention('grandchild')
  finishInitialization(true)
  await applying
  resolveNavigation({ session_id: 'grandchild', name: '首屏后代问题', parent_session_id: 'child', tree_root_session_id: 'executor' })
  await navigating
  assert.equal(workspace.state.isFilePanelOpen.value, true, '初始空query不能使已经发起的授权导航失效')
  assert.equal(workspace.state.agentPanelActiveSectionKey.value, 'session:grandchild')
  assert.equal(assistant.router.currentRoute.value.query.session_id, 'grandchild')
  await assistant.router.replace({ query: {} })
  await setImmediate()
  assert.equal(workspace.state.isFilePanelOpen.value, false, '用户实际移除轨迹query仍沿用既有关闭行为')
})

test('其他页面保存的资料在保活返回后生效，旧草稿仅修改用户编辑的字段', async (t) => {
  const { state, active, agentApi, result } = await mountAssistant(t)
  state.openEditor()
  state.form.name = '本地编辑的名字'
  active.value = false
  await nextTick()
  result.model_available = false
  Object.assign(result.assistant, {
    name: '另一页面的名字', icon: '/icons/assistant/leaf.svg',
    system_prompt: '远端偏好'
  })
  active.value = true
  await nextTick()
  await setImmediate()
  assert.equal(state.modelAvailable.value, false)
  assert.deepEqual(state.assistant.value, result.assistant)
  assert.equal(state.form.name, '本地编辑的名字')
  const request = t.mock.method(agentApi, 'updateAssistant', async patch => {
    Object.assign(result.assistant, patch)
    return structuredClone(result)
  })
  await state.saveAssistant()
  assert.deepEqual(request.mock.calls[0].arguments[0], { name: '本地编辑的名字' })
  state.openEditor()
  assert.equal(Object.hasOwn(state.form, 'icon'), false)
  assert.equal(state.form.system_prompt, '远端偏好')
  await state.saveAssistant()
  assert.equal(request.mock.calls.length, 1, '未修改资料时关闭编辑即可')
})

test('保活状态请求乱序返回时，只采用最近一次刷新结果', async (t) => {
  const h = await mountAssistant(t, false)
  const replies = []
  t.mock.method(h.agentApi, 'getAssistant', () => new Promise(resolve => replies.push(resolve)))
  h.state.openEditor()
  h.state.form.name = '未保存的草稿'
  for (let index = 0; index < 2; index++) {
    h.active.value = false
    await nextTick()
    h.active.value = true
    await nextTick()
    await setImmediate()
  }
  assert.equal(replies.length, 2)
  replies[1]({ ...h.result, model_available: true })
  await setImmediate()
  assert.equal(h.state.modelAvailable.value, true)
  replies[0]({ ...h.result, model_available: false })
  await setImmediate()
  assert.equal(h.state.modelAvailable.value, true, '过期的不可用响应不能覆盖已修复状态')
  assert.equal(h.state.form.name, '未保存的草稿')
})

test('重新检查时资料读取权限已撤回，关闭编辑界面并显示可重试错误', async (t) => {
  const { state, agentApi } = await mountAssistant(t)
  state.openEditor()
  agentApi.getAssistant.mock.mockImplementation(async () => { throw Object.assign(new Error('助理不可见'), { status: 404 }) })
  await state.refreshAvailability()
  assert.equal(state.editing.value, false)
  assert.equal(state.assistant.value, null)
  assert.equal(state.loadError.value, '助理不可见')
})

test('助理设置草稿不包含模型、知识库和压缩参数', async (t) => {
  const { state, agentApi } = await mountAssistant(t)
  agentApi.getAssistantSettings.mock.mockImplementation(async () => ({
    context: { model: 'fixture:original', knowledges: ['one'], summary_keep_messages: 4, plugins: ['scheduled-tasks'] },
    configurable_items: {
      model: { kind: 'llm' },
      knowledges: { kind: 'knowledges', type: 'list' },
      summary_threshold: { type: 'number' },
      summary_keep_messages: { type: 'number' },
      summary_prompt: { kind: 'prompt', type: 'string' },
      summary_tool_result_token_limit: { type: 'number' },
      max_execution_steps: { type: 'number' },
      model_retry_times: { type: 'number' },
      plugins: { kind: 'plugins', type: 'list', default: ['scheduled-tasks'] }
    }
  }))
  state.openEditor()
  await setImmediate()
  assert.deepEqual(Object.keys(state.runtimeConfigItems.value), ['plugins'])
  assert.deepEqual(state.runtimeConfig.value, { plugins: ['scheduled-tasks'] })
})

test('近期事件读取采用服务端状态，刷新失败保留上次事件并允许恢复', async (t) => {
  const { state, agentApi } = await mountAssistant(t, true, undefined, true)
  const events = [{ inbox_id: 'received', title: '资料更新', input_id: null, error: '助理模型暂不可用' }]
  const queue = { paused: true, active_turn_status: null, waiting_for: null }
  const request = t.mock.method(agentApi, 'getAssistantInbox', async () => ({ events, queue }))
  await state.read()
  assert.deepEqual(state.page.value, { events, queue })
  assert.equal(state.loading.value, false)
  request.mock.mockImplementation(async () => { throw new Error('事件暂时无法读取') })
  await state.read()
  assert.equal(state.error.value, '事件暂时无法读取')
  assert.deepEqual(state.page.value, { events, queue })
  assert.equal(state.loading.value, false)
  const completed = [{ ...events[0], input_id: 'input', input_status: 'consumed', error: null, execution_status: 'completed' }]
  request.mock.mockImplementation(async () => ({ events: completed, queue }))
  await state.read()
  assert.deepEqual(state.page.value, { events: completed, queue })
  assert.equal(state.error.value, '')
})

test('收件刷新过期响应不能覆盖新文件夹，撤回访问后不保留旧信', async (t) => {
  const { state, agentApi } = await mountAssistant(t, true, undefined, true)
  const first = Promise.withResolvers()
  const second = { events: [{ inbox_id: 'sent', recipient: { uid: 'peer' } }] }
  const request = t.mock.method(agentApi, 'getAssistantInbox', async params => params.folder === 'inbox' ? first.promise : second)
  const stale = state.read()
  state.folder.value = 'sent'
  await nextTick()
  await state.read()
  first.resolve({ events: [{ inbox_id: 'original' }] })
  await stale
  assert.deepEqual(state.page.value, second)
  assert.equal(request.mock.calls[0].arguments[1].aborted, true)
  request.mock.mockImplementation(async () => { throw Object.assign(new Error('不可访问'), { status: 403 }) })
  await state.read()
  assert.equal(state.page.value.events, undefined)
  assert.ok(state.error.value)
})
