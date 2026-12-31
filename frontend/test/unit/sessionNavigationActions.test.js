import assert from 'node:assert/strict'
import test from 'node:test'
import { message } from 'ant-design-vue'
import { createPinia, disposePinia, getActivePinia, setActivePinia } from 'pinia'
import { createSSRApp, h, reactive } from 'vue'
import { createMemoryHistory, createRouter, isNavigationFailure, NavigationFailureType, routerKey, routeLocationKey } from 'vue-router'
import { renderToString } from 'vue/server-renderer'
import { createTestServer } from '../helpers/createTestServer.js'

/** 加载真实导航组件，在 store、路由和请求边界控制竞态。 */
async function setup(t, activeRouter) {
  const previousStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const previousPinia = getActivePinia()
  let server, pinia
  t.after(async () => {
    if (pinia) disposePinia(pinia)
    setActivePinia(previousPinia)
    await server?.close()
    if (previousStorage) Object.defineProperty(globalThis, 'localStorage', previousStorage)
    else delete globalThis.localStorage
  })
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom' })
  pinia = createPinia()
  setActivePinia(pinia)
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
  const { useChatThreadsStore } = await server.ssrLoadModule('/src/modules/session/model/chatThreads.js')
  const { useChatUIStore } = await server.ssrLoadModule('/src/modules/session/model/chatUI.js')
  const { useProjectsStore } = await server.ssrLoadModule('/src/modules/projects/model/projects.js')
  const { projectApi } = await server.ssrLoadModule('/src/apis/project_api.js')
  const userStore = useUserStore(pinia), chatThreadsStore = useChatThreadsStore(pinia), projectsStore = useProjectsStore(pinia)
  userStore.applySession({ user_id: 'a', access_token: 'test-session' })
  const route = reactive({ params: { thread_id: 'shared' } })
  const router = activeRouter || { push() {}, replace() {} }
  const { default: component } = await server.ssrLoadModule('/src/modules/session/ui/SessionNavigation.vue')
  let state
  const app = createSSRApp({ setup() {
    state = component.setup({ panel: false, active: true, visible: true }, { expose() {}, emit() {} })
    return () => h('div')
  } })
  app.use(pinia)
  app.provide(routerKey, router)
  app.provide(routeLocationKey, route)
  await renderToString(app)
  return { state, userStore, chatThreadsStore, chatUIStore: useChatUIStore(pinia), projectsStore, projectApi, router }
}

test('旧账号归档响应不能将新账号的同名线程导航到空白页', async (t) => {
  let finish, navigations = 0
  const h = await setup(t)
  t.mock.method(h.chatThreadsStore, 'archiveThread', () => new Promise(resolve => { finish = resolve }))
  t.mock.method(h.router, 'replace', () => { navigations++ })
  const pending = h.state.handleArchiveChat('shared')
  h.userStore.applySession({ user_id: 'b', access_token: 'test-session' })
  finish()
  await pending
  assert.equal(navigations, 0)
})

test('旧账号重命名响应不能改写新账号项目或解除其等待状态', async (t) => {
  let finish, replacements = 0
  const h = await setup(t)
  t.mock.method(message, 'success', () => assert.fail('过期动作不应通知新账号成功'))
  t.mock.method(h.projectApi, 'renameProject', () => new Promise(resolve => { finish = resolve }))
  t.mock.method(h.projectsStore, 'replaceProject', () => { replacements++ })
  const pending = h.state.handleRenameProject({ projectId: 'a-project', name: '新名称' })
  h.userStore.applySession({ user_id: 'b', access_token: 'test-session' })
  h.state.projectPendingId.value = 'b-project'
  finish({ id: 'a-project' })
  await pending
  assert.equal(replacements, 0)
  assert.equal(h.state.projectPendingId.value, 'b-project')
})

test('同一账号重登后旧项目操作失败，不能通知当前用户或解除新操作的等待状态', async (t) => {
  const h = await setup(t)
  const response = Promise.withResolvers()
  const notify = t.mock.method(message, 'error', () => {})
  t.mock.method(h.projectApi, 'renameProject', () => response.promise)
  const login = () => h.userStore.applySession({ user_id: 'a', access_token: 'same', role: 'user' })
  login()
  const pending = h.state.handleRenameProject({ projectId: 'project', name: '旧标题' })
  login()
  h.state.projectPendingId.value = 'new-request'
  response.reject(new Error('上一次保存失败'))
  await pending
  assert.equal(notify.mock.callCount(), 0)
  assert.equal(h.state.projectPendingId.value, 'new-request')
})

test('删除项目排队期间切账号不能以新身份请求或解除新操作的等待状态', async (t) => {
  let deletes = 0
  const h = await setup(t)
  t.mock.method(message, 'success', () => assert.fail('过期动作不应通知新账号成功'))
  t.mock.method(h.projectApi, 'deleteProject', async () => { deletes++ })
  const started = Promise.withResolvers()
  const gate = Promise.withResolvers()
  const ahead = h.chatThreadsStore.withThreadListUpdate(() => {
    started.resolve()
    return gate.promise
  })
  await started.promise
  t.mock.method(h.chatThreadsStore, 'removeThreadsByProject', () => assert.fail('过期动作不能清理当前账号线程'))
  t.mock.method(h.projectsStore, 'removeProject', () => assert.fail('过期动作不能清理当前账号项目'))
  const pending = h.state.handleDeleteProject('a-project')
  h.userStore.applySession({ user_id: 'b', access_token: 'test-session' })
  h.state.projectPendingId.value = 'b-project'
  gate.resolve()
  await Promise.all([ahead, pending])
  assert.equal(deletes, 0)
  assert.equal(h.state.projectPendingId.value, 'b-project')
})

test('项目新建只请求路由，创建中保留当前导航', async (t) => {
  const h = await setup(t)
  const push = t.mock.method(h.router, 'push', async () => {})
  const finishCreation = h.chatThreadsStore.beginThreadCreation()
  await h.state.handleCreateProjectChat('a-project')
  assert.equal(push.mock.callCount(), 0)
  finishCreation()
  await h.state.handleCreateProjectChat('a-project')
  assert.deepEqual(push.mock.calls.map(call => call.arguments[0]), [
    { name: 'AgentComp', query: { project_id: 'a-project' } }
  ])
})

for (const { entry, openDraft, query } of [
  { entry: '搜索', openDraft: (state) => state.handleCreateSessionFromSearch(), query: {} },
  { entry: '项目', openDraft: (state) => state.handleCreateProjectChat('a-project'), query: { project_id: 'a-project' } }
]) {
  test(`${entry}的新建对话导航取消后保留原返回目标`, async (t) => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { name: 'AgentComp', path: '/agent', component: {} },
        { name: 'AgentCompWithThreadId', path: '/agent/:thread_id', component: {} }
      ]
    })
    await router.push('/agent/shared')
    const { state, chatUIStore } = await setup(t, router)
    chatUIStore.lastThreadId = 'shared'
    router.beforeEach(() => false)
    const stopped = new Promise(resolve => router.afterEach((to, _from, failure) => resolve({ to, failure })))

    await openDraft(state)
    const { to, failure } = await stopped

    assert.ok(isNavigationFailure(failure, NavigationFailureType.aborted))
    assert.deepEqual(to.query, query)
    assert.equal(router.currentRoute.value.path, '/agent/shared')
    assert.equal(chatUIStore.lastThreadId, 'shared')
  })
}

test('项目删除响应晚于账号切换时不能清除新账号线程或等待状态', async (t) => {
  let finish
  const h = await setup(t)
  t.mock.method(message, 'success', () => assert.fail('过期动作不应通知新账号成功'))
  t.mock.method(h.projectApi, 'deleteProject', () => new Promise(resolve => { finish = resolve }))
  t.mock.method(h.chatThreadsStore, 'withThreadListUpdate', operation => operation())
  t.mock.method(h.chatThreadsStore, 'removeThreadsByProject', () => assert.fail('旧响应不能清理新账号线程'))
  t.mock.method(h.projectsStore, 'removeProject', () => assert.fail('旧响应不能清理新账号项目'))
  const pending = h.state.handleDeleteProject('a-project')
  h.userStore.applySession({ user_id: 'b', access_token: 'test-session' })
  h.state.projectPendingId.value = 'b-project'
  finish()
  await pending
  assert.equal(h.state.projectPendingId.value, 'b-project')
})
