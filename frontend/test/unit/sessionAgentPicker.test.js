import assert from 'node:assert/strict'
import test from 'node:test'
import { createRenderer, reactive, ssrContextKey } from 'vue'
import { createPinia, disposePinia } from 'pinia'
import { createTestServer } from '../helpers/createTestServer.js'

test('首次打开编辑器时切换智能体或部门会取消旧操作，重试只编辑当前智能体', async (t) => {
  const server = await createTestServer({ server: { middlewareMode: true } })
  const pinia = createPinia()
  let picker, app
  t.after(async () => {
    app?.unmount()
    disposePinia(pinia)
    await server.close()
  })
  const { default: component } = await server.ssrLoadModule('/src/modules/agents/ui/SessionAgentPicker.vue')
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js')
  const { agentApi } = await server.ssrLoadModule('/src/apis/agent_api.js')
  const backends = t.mock.method(agentApi, 'getAgentBackends', async () => ({ backends: [] }))
  const props = reactive({ agentId: 'first' })
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  app = renderer.createApp({
    setup() {
      picker = component.setup(props, { expose() {} })
      return () => null
    }
  })
  app.use(pinia).provide(ssrContextKey, {}).mount({})
  const user = useUserStore(pinia)
  const opened = []
  picker.agentEditModalRef.value = { openEdit: (id) => opened.push(id), close() {} }

  const first = picker.openAgentManagement('edit')
  props.agentId = 'second'
  await first
  assert.deepEqual(opened, [])
  const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')
  const profile = Promise.withResolvers()
  t.mock.method(authApi, 'getCurrentUser', () => profile.promise)
  const updating = user.getCurrentUser()
  const previousDepartment = picker.openAgentManagement('edit')
  profile.resolve({ department_id: 2 })
  await Promise.all([updating, previousDepartment])
  assert.deepEqual(opened, [])
  await picker.openAgentManagement('edit')
  assert.deepEqual(opened, ['second'])
  assert.equal(backends.mock.callCount(), 0)
})
