import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createRenderer, h, ssrContextKey } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import { setImmediate } from 'node:timers/promises'
import { createTestServer } from '../helpers/createTestServer.js'

/** 在公开请求边界控制能力发现，导航与知识库仍由真实布局装配。 */
async function mountLayout(t, discovery = async () => ({ capabilities: { features: { knowledge: true } } }), extensionsPath) {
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
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/extensions', name: 'ExtensionsComp' },
      { path: '/extensions/knowledge-bases/:kbId', name: 'ExtensionKnowledgeBaseDetail' },
      { path: '/extensions/knowledge-bases/:kbId/evaluation/:datasetId', name: 'ExtensionEvaluationBenchmarkDetail' }
    ].map(route => ({ ...route, component: { render: () => h('div') } }))
  })
  let layout
  let extensions
  let child
  if (extensionsPath) {
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    useUserStore().userRole = 'admin'
    const { useBackgroundJobsStore } = await server.ssrLoadModule('/src/modules/background-jobs/model/jobs.js')
    t.mock.method(useBackgroundJobsStore(), 'loadJobs', async () => {})
    const { default: Extensions } = await server.ssrLoadModule('/src/pages/ExtensionsView.vue')
    child = { setup() {
      extensions = Extensions.setup({}, { expose() {} })
      return () => h('div')
    } }
    await router.push(extensionsPath)
  }
  app = renderer.createApp({ setup() {
    layout = Layout.setup({}, { expose() {} })
    return () => h(child || 'div')
  } })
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
    calls, requests, interval, clear, visibility, layout, extensions, router,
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
  assert.equal(h.calls.filter(method => method === 'loadKnowledgeBases').length, 1)
})

test('能力发现仍在等待时，导航不被阻塞且尚不读取布局管理列表', async (t) => {
  const h = await mountLayout(t, () => new Promise(() => {}))
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
  assert.ok(h.calls.includes('loadThreads'))
  assert.ok(h.calls.includes('loadProjects'))
})


test('扩展导航等待能力结果，知识库关闭时转到技能并保留其他扩展', async (t) => {
  const discovery = Promise.withResolvers()
  const h = await mountLayout(t, () => discovery.promise, '/extensions?tab=knowledge&source=old#entry')
  const sidebar = () => h.layout.mainList.value.find(item => item.path === '/extensions').name
  const tabs = () => h.extensions.extensionTabs.value.map(tab => tab.key)

  assert.equal(sidebar(), '技能')
  assert.deepEqual(tabs(), ['skills', 'tools', 'mcp'])
  assert.equal(h.extensions.activeTab.value, 'skills')
  assert.equal(h.router.currentRoute.value.query.tab, 'knowledge', '发现未完成时保留旧标签链接')

  discovery.resolve({ capabilities: { features: { knowledge: false } } })
  await setImmediate()
  assert.equal(h.router.currentRoute.value.fullPath, '/extensions?source=old#entry')

  for (const path of ['/extensions/knowledge-bases/old', '/Extensions/Knowledge-Bases/old/evaluation/old/']) {
    await h.router.push(path)
    assert.equal(h.extensions.isDetailPage.value, false)
    await setImmediate()
    assert.equal(h.router.currentRoute.value.fullPath, '/extensions')
  }
  assert.deepEqual(h.requests, ['/api/system/discovery'])
  assert.equal(h.calls.includes('loadKnowledgeBases'), false)
})

test('知识库开启时恢复管理员的目录和详情入口', async (t) => {
  const discovery = Promise.withResolvers()
  const path = '/extensions/knowledge-bases/current'
  const h = await mountLayout(t, () => discovery.promise, path)
  assert.equal(h.extensions.isDetailPage.value, false)
  assert.equal(h.router.currentRoute.value.fullPath, path)

  discovery.resolve({ capabilities: { features: { knowledge: true } } })
  await setImmediate()
  assert.equal(h.extensions.isDetailPage.value, true)
  assert.equal(h.router.currentRoute.value.fullPath, path)
  assert.equal(h.layout.mainList.value.find(item => item.path === '/extensions').name, '知识库 · 技能')
  await h.router.push('/extensions')
  assert.deepEqual(h.extensions.extensionTabs.value.map(tab => tab.key), ['knowledge', 'skills', 'tools', 'mcp'])
  assert.equal(h.extensions.activeTab.value, 'knowledge')
})


test('能力发现完成前点选技能，知识库开启后仍留在技能页', async (t) => {
  const discovery = Promise.withResolvers()
  const h = await mountLayout(t, () => discovery.promise, '/extensions')
  assert.equal(h.extensions.activeTab.value, 'skills')
  h.extensions.activeTab.value = 'skills'
  await setImmediate()
  assert.equal(h.router.currentRoute.value.query.tab, 'skills')

  discovery.resolve({ capabilities: { features: { knowledge: true } } })
  await setImmediate()
  assert.equal(h.extensions.activeTab.value, 'skills')
})
