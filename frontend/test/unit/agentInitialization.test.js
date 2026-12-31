import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { message } from 'ant-design-vue'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'

async function setupAgentServer(t, { storage = false } = {}) {
  if (storage) globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const server = await createTestServer({ server: { middlewareMode: true } })
  const pinia = createPinia()
  setActivePinia(pinia)
  t.after(async () => {
    disposePinia(pinia)
    await server.close()
    if (storage) delete globalThis.localStorage
  })
  return server
}

test('替换认证会话立即清空账号数据，旧 Agent 更新不能写回新目录', async (t) => {
  const server = await setupAgentServer(t, { storage: true })
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { useProjectsStore } = await server.ssrLoadModule('/src/modules/projects/model/projects.js')
  const { useSessionFeedbackStore } = await server.ssrLoadModule('/src/modules/session/model/sessionFeedback.js')
  const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
  const user = useUserStore()
  const store = useAgentStore()
  const projects = useProjectsStore()
  const feedback = useSessionFeedbackStore()
  t.mock.method(agentApi, 'getAgents', async () => ({ agents: [{ agent_id: user.uid, can_run: true }] }))
  t.mock.method(agentApi, 'getAgentDetail', async (id) => ({ agent: { agent_id: id } }))
  t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: [] }))
  t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
  let completeEdit
  t.mock.method(agentApi, 'updateAgent', () => new Promise((resolve) => { completeEdit = resolve }))

  user.applySession({ access_token: 'account-a-token', uid: 'account-a', role: 'user' })
  await store.initialize()
  assert.equal(store.selectedAgentId, 'account-a')
  projects.upsertProject({ id: 'account-a-project' })
  feedback.getEntry('a-thread', 'a-run').record = { rating: 'like' }
  const edit = store.updateAgentProfile('account-a', { name: '新名称' })

  user.applySession({ access_token: 'account-b-token', uid: 'account-b', role: 'user' })
  assert.deepEqual(store.agents, [])
  assert.equal(store.selectedAgentId, null)
  assert.deepEqual(projects.projects, [])
  assert.equal(feedback.getEntry('a-thread', 'a-run').record, null)
  await store.initialize()
  completeEdit({ agent: { agent_id: 'account-a', name: '新名称' } })
  await edit
  assert.equal(store.selectedAgentId, 'account-b')
  assert.deepEqual(Object.keys(store.agentDetails), ['account-b'])

  const directory = []
  t.mock.method(agentApi, 'getAgents', () => new Promise((resolve) => directory.push(resolve)))
  await refreshProfile(server, user, { role: 'admin', department_id: 1 })
  assert.deepEqual(store.agents, [])
  assert.deepEqual(store.agentDetails, {})
  assert.equal(store.selectedAgentId, 'account-b')
  await setImmediate()
  assert.equal(directory.length, 1)
  await refreshProfile(server, user, { role: 'user' })
  await setImmediate()
  assert.equal(directory.length, 2, '未完成的初始化也必须重新核对权限')
  directory[1]({ agents: [
    { agent_id: 'first', can_run: true, is_default: true },
    { agent_id: 'account-b', can_run: true }
  ] })
  await store.initialize()
  directory[0]({ agents: [{ agent_id: 'admin-only', can_run: true }] })
  await setImmediate()
  assert.equal(store.selectedAgentId, 'account-b', '角色变化保留仍有权限的草稿选择')
  assert.deepEqual(store.agents.map((agent) => agent.agent_id), ['first', 'account-b'])
  assert.deepEqual(Object.keys(store.agentDetails), ['account-b'])

  const details = []
  t.mock.method(agentApi, 'getAgentDetail', () => new Promise((resolve) => details.push(resolve)))
  const panels = [store.fetchAgentDetail('first'), store.fetchAgentDetail('first', true, { joinPending: true })]
  assert.equal(details.length, 1, '两个会话共用一次详情请求')
  const previous = store.fetchAgentDetail('first', true)
  details[1]({ agent: { agent_id: 'first', can_run: true } })
  await previous
  const refresh = store.fetchAgentDetail('first', true)
  details[2]({ agent: { agent_id: 'first', can_run: false } })
  await refresh
  details[0]({ agent: { agent_id: 'first', can_run: true } })
  assert.deepEqual((await Promise.all(panels)).map((agent) => agent.can_run), [false, false])
  assert.equal(store.agentDetails.first.can_run, false, '强制刷新后迟到的旧详情不能恢复已撤销的使用权')

  t.mock.method(agentApi, 'deleteAgent', async () => {})
  const beforeDelete = store.fetchAgents()
  directory[2]({ agents: [...store.agents, { agent_id: 'removed', can_run: true }] })
  await beforeDelete
  const selecting = store.selectAgent('removed')
  assert.equal(details.length, 4)
  await store.deleteAgent('removed')
  details.at(-1)({ agent: { agent_id: 'removed', can_run: true } })
  await selecting
  assert.equal(store.agentDetails.removed, undefined)
  assert.equal(store.selectedAgentId, 'account-b', '删除后迟到的详情不能覆盖草稿选择')
})

test('目录刷新保留读取期间已提交的新增、编辑和删除，也接收其他更新', async (t) => {
  const server = await setupAgentServer(t)
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { agentApi } = await server.ssrLoadModule('/src/apis/index.js')
  const directory = Promise.withResolvers()
  t.mock.method(agentApi, 'getAgents', () => directory.promise)
  t.mock.method(agentApi, 'createAgent', async () => ({ agent: { agent_id: 'created', name: 'Beta' } }))
  t.mock.method(agentApi, 'updateAgent', async () => ({ agent: { agent_id: 'edited', name: 'Alpha' } }))
  t.mock.method(agentApi, 'deleteAgent', async () => {})
  const store = useAgentStore()
  const refresh = store.fetchAgents()
  await Promise.all([
    store.createAgent({ name: 'Beta' }),
    store.updateAgentProfile('edited', { name: 'Alpha' }),
    store.deleteAgent('removed')
  ])
  directory.resolve({ agents: [
    { agent_id: 'edited', name: 'Old' }, { agent_id: 'removed' }, { agent_id: 'other', name: 'Gamma' }
  ] })
  await refresh
  assert.deepEqual(store.agents.map((agent) => agent.name), ['Alpha', 'Beta', 'Gamma'])
})

test('草稿采用最后一次选择，迟到的详情和默认项不能覆盖手动选择', async (t) => {
  const server = await setupAgentServer(t)
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
  const store = useAgentStore()
  const directory = Promise.withResolvers()
  const details = new Map()
  t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: [] }))
  t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
  t.mock.method(agentApi, 'getAgents', () => directory.promise)
  t.mock.method(agentApi, 'getAgentDetail', (id) => new Promise((resolve) => {
    details.set(id, () => resolve({ agent: { agent_id: id, can_run: true } }))
  }))

  const first = store.selectAgent('a')
  const second = store.selectAgent('b')
  details.get('b')()
  await second
  assert.equal(store.selectedAgentId, 'b')
  assert.equal(store.isLoadingConfig, false)
  details.get('a')()
  await first
  assert.equal(store.selectedAgentId, 'b')

  const initializing = store.initialize()
  const manual = store.selectAgent('c')
  directory.resolve({ agents: [
    { agent_id: 'a', can_run: true, is_default: true },
    { agent_id: 'c', can_run: true },
    { agent_id: 'd', can_run: true }
  ] })
  await setImmediate()
  assert.equal(store.isLoadingConfig, true)
  details.get('c')()
  await Promise.all([manual, initializing])
  assert.equal(store.selectedAgentId, 'c')
  assert.equal(store.isInitialized, true)

  const revoked = store.selectAgent('d')
  t.mock.method(agentApi, 'getAgents', async () => ({ agents: [{ agent_id: 'a', can_run: true }] }))
  await store.fetchAgents()
  assert.equal(store.selectedAgentId, 'a')
  details.get('d')()
  await revoked
  assert.equal(store.selectedAgentId, 'a', '刷新时撤权的候选不能靠迟到的详情恢复')
})

test('默认选择使用默认标记，不把其他内置角色当作默认助手', async (t) => {
  const server = await setupAgentServer(t, { storage: true })
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
  const agents = [
    { agent_id: 'deep-research', name: '深度研究', is_builtin: true, is_default: false, can_run: true },
    { agent_id: 'default-chatbot', name: '智能助手', is_builtin: true, is_default: true, can_run: true }
  ]
  const directory = t.mock.method(agentApi, 'getAgents', async () => ({ agents }))
  t.mock.method(agentApi, 'getAgentDetail', async (id) => ({ agent: agents.find((agent) => agent.agent_id === id) }))
  t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: [] }))
  t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
  const store = useAgentStore()
  await store.initialize()
  assert.equal(store.selectedAgentId, 'default-chatbot')
  assert.equal(store.agents[0].agent_id, 'default-chatbot')

  directory.mock.mockImplementationOnce(async () => ({ agents: [agents[0]] }))
  await store.fetchAgents()
  assert.equal(store.selectedAgentId, 'deep-research', '当前智能体已撤权，草稿改用可运行的智能体')
  assert.equal(store.agentDetails['default-chatbot'].name, '智能助手', '保留历史会话使用的详情')
  await store.selectAgent('default-chatbot')
  assert.equal(store.selectedAgentId, 'deep-research', '旧链接不能选回已撤权的智能体')
  directory.mock.mockImplementationOnce(async () => ({ agents: [{ ...agents[0], can_run: false }] }))
  await store.fetchAgents()
  assert.equal(store.selectedAgent, null, '只可管理的智能体不能用于草稿')

  store.reset()
  store.selectedAgentId = 'deep-research'
  await store.initialize()
  assert.equal(store.selectedAgentId, 'deep-research', '保留仍可运行的已有选择')

  store.reset()
  store.selectedAgentId = 'deleted-agent'
  await store.initialize()
  assert.equal(store.selectedAgentId, 'default-chatbot', '失效的选择回到默认助手')

  store.reset()
  agents[1].can_run = false
  store.selectedAgentId = 'default-chatbot'
  await store.initialize()
  assert.equal(store.selectedAgentId, 'deep-research', '默认助手不可运行时只选择可运行角色')

  store.reset()
  agents[0].can_run = false
  await store.initialize()
  assert.equal(store.selectedAgentId, null)
})

test('默认智能体详情加载失败时仍加载知识库和工具名称', async (t) => {
  const server = await setupAgentServer(t)
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
  const store = useAgentStore()
  const knowledgeBases = [{ name: '参考资料' }]
  const tools = [{ name: 'calculator', display_name: '计算器' }]
  t.mock.method(agentApi, 'getAgents', async () => ({ agents: [{ agent_id: 'default-chatbot', can_run: true }] }))
  t.mock.method(agentApi, 'getAgentDetail', async () => { throw new Error('详情不可用') })
  t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: knowledgeBases }))
  t.mock.method(toolApi, 'getTools', async () => ({ data: tools }))
  t.mock.method(console, 'error', () => {})
  t.mock.method(message, 'error', () => {})

  await store.initialize()
  assert.equal(store.isInitialized, false)
  assert.deepEqual(store.availableKnowledgeBases, knowledgeBases)
  assert.deepEqual(store.toolMetadata, tools)
})

test('并发入口等待目录准备后再继续，重置后可以重新初始化', async (t) => {
  const server = await setupAgentServer(t, { storage: true })
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
  const directory = []
  const getAgents = t.mock.method(agentApi, 'getAgents', () => new Promise((resolve) => directory.push(resolve)))
  t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: [] }))
  t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
  const store = useAgentStore()
  const manager = store.fetchAgents({ notify: false })
  const first = store.initialize()
  let secondReady = false
  const second = store.initialize().then(() => {
    secondReady = true
  })
  await Promise.resolve()
  assert.equal(directory.length, 1, '管理页和导航共用一次目录读取')
  assert.equal(secondReady, false, '目录响应前第二个入口必须保持等待')
  assert.equal(store.isInitialized, false)
  directory.shift()({ agents: [] })
  await Promise.all([manager, first, second])
  assert.equal(store.isInitialized, true)
  assert.equal(secondReady, true)
  t.mock.method(console, 'error', () => {})
  getAgents.mock.mockImplementationOnce(async () => { throw new Error('读取失败') })
  await assert.rejects(store.fetchAgents({ notify: false }), /读取失败/)
  assert.equal(store.isLoadingAgents, false)
  const manual = store.fetchAgents({ notify: false })
  assert.equal(directory.length, 1, '失败后手动刷新重新读取目录')
  directory.shift()({ agents: [{ agent_id: 'manual' }] })
  await manual
  assert.equal(store.agents[0].agent_id, 'manual')
  assert.equal(store.error, null)
  const knowledge = [], tools = []
  t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', () => new Promise((resolve) => knowledge.push(resolve)))
  t.mock.method(toolApi, 'getTools', () => new Promise((resolve) => tools.push(resolve)))
  t.mock.method(agentApi, 'getAgentDetail', async (id) => ({ agent: { agent_id: id } }))
  store.reset()
  const oldUser = store.initialize()
  store.reset()
  const newUser = store.initialize()
  assert.equal(directory.length, 2, '新身份必须请求自己的目录')
  directory[0]({ agents: [{ id: 'old-user-agent', agent_id: 'old-user-agent' }] })
  knowledge[0]({ knowledge_bases: [{ id: 'old-user-kb' }] })
  tools[0]({ data: [{ name: 'old-user-tool' }] })
  await oldUser
  assert.equal(store.isLoadingAgents, true, '旧身份的响应不能结束新身份的加载')
  assert.deepEqual(store.agents, [])
  assert.deepEqual(store.availableKnowledgeBases, [])
  assert.deepEqual(store.toolMetadata, [])
  assert.equal(store.isInitialized, false)
  let joinedReady = false
  const joined = store.initialize().then(() => { joinedReady = true })
  await Promise.resolve()
  assert.equal(directory.length, 2, '旧请求 finally 不得丢失新请求的 Owner')
  assert.equal(joinedReady, false)
  directory[1]({ agents: [
    { agent_id: 'new-user-agent', is_default: true, can_run: true },
    { agent_id: 'another-agent', can_run: true }
  ] })
  await setImmediate()
  assert.equal(store.isInitialized, true, '展示元数据仍在途，目录入口即可使用')
  assert.equal(store.selectedAgentId, 'new-user-agent')
  assert.equal(joinedReady, true, '共用初始化的入口也能继续')
  await Promise.all([newUser, joined])

  knowledge[1]({ knowledge_bases: [{ id: 'new-user-kb' }] })
  tools[1]({ data: [{ name: 'new-user-tool' }] })
  await setImmediate()
  assert.deepEqual(store.availableKnowledgeBases, [{ id: 'new-user-kb' }])
  assert.deepEqual(store.toolMetadata, [{ name: 'new-user-tool' }])

  let finishDetail
  t.mock.method(agentApi, 'getAgentDetail', () => new Promise((resolve) => { finishDetail = resolve }))
  const oldSelection = store.selectAgent('another-agent')
  store.reset()
  finishDetail({ agent: { agent_id: 'another-agent', config_json: { context: { model: 'old-model' } } } })
  await oldSelection
  assert.deepEqual(store.agentDetails, {})
  assert.equal(store.selectedAgentId, null)
})
