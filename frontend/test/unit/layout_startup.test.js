import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createRenderer, h, inject, ssrContextKey } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import { setImmediate } from 'node:timers/promises'
import { createTestServer } from '../helpers/createTestServer.js'

/** 在公开请求边界控制能力发现，导航与知识库仍由真实布局装配。 */
async function mountLayout(t, discovery = async () => ({ capabilities: { features: { knowledge: true } } }), { withExtensions = false } = {}) {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  globalThis.window = { addEventListener() {}, removeEventListener() {} }
  const visibility = new EventTarget()
  visibility.visibilityState = 'visible'
  const server = await createTestServer({
    server: { middlewareMode: true, hmr: false },
    appType: 'custom'
  })
  const pinia = createPinia()
  setActivePinia(pinia)
  let app
  t.after(async () => {
    app?.unmount()
    disposePinia(pinia)
    await server.close()
    delete globalThis.document
    delete globalThis.window
    delete globalThis.localStorage
  })
  const calls = [], requests = []
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(url)
    assert.equal(url, '/api/system/discovery')
    return Response.json(await discovery())
  })
  for (const [module, storeName, method, pending] of [
    ['settings/model/info', 'useInfoStore', 'loadInfoConfig', true],
    ['settings/model/config', 'useConfigStore', 'refreshConfig', false],
    ['session/model/chatThreads', 'useChatThreadsStore', 'loadThreads', false],
    ['projects/model/projects', 'useProjectsStore', 'loadProjects', false]
  ]) {
    const exports = await server.ssrLoadModule(`/src/modules/${module}.js`)
    const store = exports[storeName]()
    t.mock.method(store, method, () => {
      calls.push(method)
      return pending ? new Promise(() => {}) : Promise.resolve()
    })
  }
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  useAgentStore().isInitialized = true
  const { default: Layout } = await server.ssrLoadModule('/src/app/layouts/AppLayout.vue')
  const renderer = createRenderer({
    createElement: () => ({}),
    createText: () => ({}),
    createComment: () => ({}),
    insert() {},
    remove() {},
    setText() {},
    setElementText() {},
    patchProp() {},
    parentNode: () => null,
    nextSibling: () => null
  })
  const router = createRouter({ history: createMemoryHistory(), routes: [] })
  let layout, extensions, navigation
  const renderPlaceholder = () => h('div')
  const child = { setup() { navigation = inject('assistantNavigation'); return renderPlaceholder } }
  router.addRoute({ path: '/manage', name: 'AgentManageComp', component: child })
  let root = { ...Layout, render: () => h(child) }
  if (withExtensions) {
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    useUserStore(pinia).userRole = 'admin'
    const { useBackgroundJobsStore } = await server.ssrLoadModule('/src/modules/background-jobs/model/jobs.js')
    t.mock.method(useBackgroundJobsStore(pinia), 'loadJobs', async () => {})
    const { default: Extensions } = await server.ssrLoadModule('/src/pages/ExtensionsView.vue')
    const page = { setup(props, context) {
      extensions = Extensions.setup(props, context)
      return renderPlaceholder
    } }
    router.addRoute({ path: '/extensions', name: 'ExtensionsComp', component: page })
    await router.push('/extensions?tab=knowledge')
    root = { setup(props, context) {
      layout = Layout.setup(props, context)
      return () => h(page)
    } }
  }
  app = renderer.createApp(root)
  app.provide(ssrContextKey, { modules: new Set() })
  app.use(pinia)
  app.use(router)
  const { useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/model/knowledgeBase.js')
  const knowledgeBase = app.runWithContext(() => useKnowledgeBaseStore())
  t.mock.method(knowledgeBase, 'loadKnowledgeBases', () => {
    calls.push('loadKnowledgeBases')
    return new Promise(() => {})
  })
  const interval = t.mock.method(globalThis, 'setInterval', () => 123)
  const clear = t.mock.method(globalThis, 'clearInterval', () => {})
  globalThis.document = visibility
  app.mount({})
  await Promise.resolve()
  await setImmediate()
  return {
    calls, requests, interval, clear, visibility, layout, extensions, navigation, router, server,
    unmount() { app.unmount(); app = null }
  }
}

test('布局导航不等待品牌或知识库，卸载后清理状态同步计时器', async (t) => {
  const h = await mountLayout(t)
  for (const method of ['loadInfoConfig', 'loadKnowledgeBases', 'loadThreads', 'loadProjects', 'refreshConfig']) {
    assert.ok(h.calls.includes(method), method)
  }
  assert.equal(h.calls.filter(method => method === 'loadKnowledgeBases').length, 1, '能力开启时读取一次布局管理列表')
  assert.deepEqual(h.requests, ['/api/system/discovery'])
  assert.equal(h.interval.mock.callCount(), 1)
  h.unmount()
  assert.equal(h.clear.mock.calls[0].arguments[0], 123)
})

test('知识库关闭或能力未明确开启时跳过布局管理列表，普通导航继续加载', async (t) => {
  for (const features of [{ knowledge: false }, { knowledge: false, assistant: true }, {}]) {
    await t.test(JSON.stringify(features), async t => {
      const h = await mountLayout(t, async () => ({ capabilities: { features } }))
      const tick = h.interval.mock.calls[0].arguments[0]
      tick()
      await setImmediate()
      assert.equal(h.navigation.enabled.value, features.assistant === true)
      assert.deepEqual(h.requests, ['/api/system/discovery'], '已确认的部署能力不再重试')
      assert.equal(h.calls.includes('loadKnowledgeBases'), false)
      assert.ok(h.calls.includes('loadThreads'))
      assert.ok(h.calls.includes('loadProjects'))
    })
  }
})

test('能力发现暂时失败后，可见页面重试并加载知识库一次', async (t) => {
  let attempts = 0
  const retry = Promise.withResolvers()
  const h = await mountLayout(t, async () => {
    if (++attempts === 1) throw new Error('discovery unavailable')
    return retry.promise
  })
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
  for (const method of ['loadThreads', 'loadProjects', 'refreshConfig']) assert.ok(h.calls.includes(method))
  const tick = h.interval.mock.calls[0].arguments[0]
  h.visibility.visibilityState = 'hidden'
  tick()
  assert.equal(attempts, 1)
  h.visibility.visibilityState = 'visible'
  h.visibility.dispatchEvent(new Event('visibilitychange'))
  assert.equal(attempts, 2, '返回页面时立即重试')
  tick()
  assert.equal(attempts, 2, '页面恢复与定时刷新共用在途请求')
  retry.resolve({ capabilities: { features: { knowledge: true } } })
  await setImmediate()
  assert.equal(h.calls.filter(method => method === 'loadKnowledgeBases').length, 1)
  tick()
  assert.equal(attempts, 2, '发现成功后停止重试')
})

test('留在可见页面时，导航刷新也能恢复能力发现', async (t) => {
  let attempts = 0
  const h = await mountLayout(t, async () => {
    if (++attempts === 1) throw new Error('discovery unavailable')
    return { capabilities: { features: { knowledge: true } } }
  })
  const tick = h.interval.mock.calls[0].arguments[0]
  assert.equal(attempts, 1)
  tick()
  await setImmediate()
  assert.equal(attempts, 2)
})

test('能力发现失败不阻塞导航，可见页面的下一次刷新恢复助理入口', async (t) => {
  let attempts = 0
  let retry
  const h = await mountLayout(t, async () => {
    if (++attempts === 1) throw new Error('discovery unavailable')
    return new Promise(resolve => { retry = resolve })
  })
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
  assert.ok(h.calls.includes('loadThreads'))
  assert.ok(h.calls.includes('loadProjects'))
  assert.ok(h.calls.includes('refreshConfig'))
  assert.equal(h.navigation.enabled.value, null)
  const tick = h.interval.mock.calls[0].arguments[0]
  tick()
  tick()
  await setImmediate()
  assert.equal(attempts, 2, '复用在途重试')
  retry({ capabilities: { features: { assistant: true, knowledge: true } } })
  await setImmediate()
  assert.equal(h.navigation.enabled.value, true)
  assert.equal(h.calls.filter(method => method === 'loadKnowledgeBases').length, 1)
})

test('能力发现仍在等待时，导航不被阻塞且尚不读取布局管理列表', async (t) => {
  const h = await mountLayout(t, () => new Promise(() => {}))
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
  assert.ok(h.calls.includes('loadThreads'))
  assert.ok(h.calls.includes('loadProjects'))
})

test('知识库关闭时，管理员的扩展入口显示技能并接住旧知识库标签链接', async (t) => {
  const { layout, extensions, router } = await mountLayout(
    t,
    async () => ({ capabilities: { features: { knowledge: false } } }),
    { withExtensions: true }
  )

  const entry = layout.secondaryNavItems.value.find((item) =>
    item.activePaths?.includes('/extensions')
  )
  assert.equal(entry.name, '技能')
  assert.equal(entry.path, '/extensions?tab=skills')
  assert.equal(extensions.extensionTabs.value.some(tab => tab.key === 'knowledge'), false)
  assert.equal(extensions.activeTab.value, 'skills')
  assert.equal(router.currentRoute.value.fullPath, '/extensions?tab=skills')
})

test('助理导航不再轮询计划任务摘要', async (t) => {
  const layout = await mountLayout(t, async () => ({ capabilities: { features: { assistant: true } } }))
  const { useUserStore } = await layout.server.ssrLoadModule('/src/modules/identity/model/user.js')
  const user = useUserStore()
  await layout.router.push({ name: 'AgentManageComp' })
  const tick = layout.interval.mock.calls[0].arguments[0]
  user.token = 'first'
  tick()
  assert.equal(layout.requests.length, 1, '只读取一次部署能力')
  await layout.router.push({ name: 'AgentManageComp', query: { tab: 'tasks' } })
  tick()
  tick()
  assert.equal(layout.requests.length, 1, '切换助理内部视图不增加导航请求')
})
