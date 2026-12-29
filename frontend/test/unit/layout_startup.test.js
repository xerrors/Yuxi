import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createRenderer, h, ssrContextKey } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import { setImmediate } from 'node:timers/promises'
import { createTestServer } from '../helpers/createTestServer.js'

const APPS_PATH = '/api/user/apikey/apps'

/** 在公开请求边界控制能力发现，导航与知识库仍由真实布局装配。 */
async function mountLayout(t, discovery = async () => ({ capabilities: { features: { knowledge: true } } }), view) {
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
    if (view === 'integration' && url === APPS_PATH) return Response.json({ apps: [{ app_id: 'demo' }] })
    assert.equal(url, '/api/system/discovery')
    return Response.json(await discovery())
  })
  for (const [module, storeName, method, pending] of [
    ['settings/model/info', 'useInfoStore', 'loadInfoConfig', true],
    ['settings/model/config', 'useConfigStore', 'refreshConfig', false],
    ['session/model/chatThreads', 'useChatThreadsStore', 'loadThreads', false],
    ['session/model/chatThreads', 'useChatThreadsStore', 'syncThreadStatuses', false],
    ['projects/model/projects', 'useProjectsStore', 'loadProjects', false]
  ]) {
    const exports = await server.ssrLoadModule(`/src/modules/${module}.js`)
    const store = exports[storeName]()
    t.mock.method(store, method, () => {
      calls.push(method)
      return pending ? new Promise(() => {}) : Promise.resolve()
    })
  }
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
  let layout, panel
  const renderPlaceholder = () => h('div')
  let root = { ...Layout, render: renderPlaceholder }
  if (view) {
    const integration = view === 'integration'
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    const user = useUserStore(pinia)
    user.userRole = integration ? 'superadmin' : 'admin'
    if (integration) user.token = 'test-session'
    const { useBackgroundJobsStore } = await server.ssrLoadModule('/src/modules/background-jobs/model/jobs.js')
    t.mock.method(useBackgroundJobsStore(pinia), 'loadJobs', async () => {})
    const { default: Page } = await server.ssrLoadModule(
      integration ? '/src/modules/settings/ui/ApiIntegrationPanel.vue' : '/src/pages/ExtensionsView.vue'
    )
    const page = { setup(props, context) {
      panel = Page.setup(props, context)
      return renderPlaceholder
    } }
    const path = integration ? '/system-manage' : '/extensions'
    router.addRoute({ path, name: integration ? 'SystemManage' : 'ExtensionsComp', component: page })
    await router.push({ path, query: { tab: integration ? 'integration' : 'knowledge' } })
    root = { setup(props, context) {
      layout = Layout.setup(props, context)
      return () => h(page)
    } }
  }
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  useAgentStore(pinia).isInitialized = true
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
    calls, requests, interval, clear, visibility, layout, panel, router,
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
  for (const features of [{ knowledge: false }, {}]) {
    await t.test(JSON.stringify(features), async t => {
      const h = await mountLayout(t, async () => ({ capabilities: { features } }))
      assert.equal(h.calls.includes('loadKnowledgeBases'), false)
      assert.ok(h.calls.includes('loadThreads'))
      assert.ok(h.calls.includes('loadProjects'))
    })
  }
})

test('能力发现失败不阻塞应用列表，集成页跟随布局重试并展示知识库端点', async (t) => {
  let attempts = 0
  const retry = Promise.withResolvers()
  const h = await mountLayout(t, async () => {
    if (++attempts === 1) throw new Error('discovery unavailable')
    return retry.promise
  }, 'integration')
  const knowledgePaths = () => h.panel.endpoints.value
    .map(item => item.path)
    .filter(path => path.includes('/knowledge/'))
  assert.deepEqual(h.panel.appRows.value, [{ app_id: 'demo' }])
  assert.equal(h.panel.knowledgeEnabled.value, null)
  assert.deepEqual(knowledgePaths(), [])
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
  for (const method of ['loadThreads', 'loadProjects', 'refreshConfig']) assert.ok(h.calls.includes(method))
  const tick = h.interval.mock.calls[0].arguments[0]
  h.visibility.visibilityState = 'hidden'
  await tick()
  assert.equal(attempts, 1)
  assert.equal(h.calls.includes('syncThreadStatuses'), false)
  h.visibility.visibilityState = 'visible'
  h.visibility.dispatchEvent(new Event('visibilitychange'))
  assert.equal(attempts, 2, '返回页面时立即重试')
  await tick()
  assert.equal(h.calls.filter(method => method === 'syncThreadStatuses').length, 1, '主栏默认展开，恢复可见后同步会话状态')
  assert.equal(attempts, 2, '页面恢复与定时刷新共用在途请求')
  assert.deepEqual(knowledgePaths(), [])
  retry.resolve({ capabilities: { features: { knowledge: true } } })
  await setImmediate()
  assert.ok(knowledgePaths().includes('/api/v1/knowledge/tools/query_kb'))
  assert.equal(h.requests.filter(url => url === APPS_PATH).length, 1)
  assert.equal(h.calls.filter(method => method === 'loadKnowledgeBases').length, 1)
  await tick()
  assert.equal(attempts, 2, '发现成功后停止重试')
})

test('知识库关闭时集成页只列智能体端点，不重复请求能力发现', async (t) => {
  const { panel, requests } = await mountLayout(
    t,
    async () => ({ capabilities: { features: { knowledge: false } } }),
    'integration'
  )
  assert.equal(panel.knowledgeEnabled.value, false)
  assert.equal(panel.endpoints.value.some(item => item.path.includes('/knowledge/')), false)
  assert.deepEqual(requests.toSorted(), ['/api/system/discovery', APPS_PATH])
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
  assert.equal(h.calls.filter(method => method === 'loadKnowledgeBases').length, 1)
})

test('能力发现仍在等待时，导航不被阻塞且尚不读取布局管理列表', async (t) => {
  const h = await mountLayout(t, () => new Promise(() => {}))
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
  assert.ok(h.calls.includes('loadThreads'))
  assert.ok(h.calls.includes('loadProjects'))
})

test('知识库关闭时，管理员的扩展入口显示技能并接住旧知识库标签链接', async (t) => {
  const { layout, panel: extensions, router } = await mountLayout(
    t,
    async () => ({ capabilities: { features: { knowledge: false } } }),
    'extensions'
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
