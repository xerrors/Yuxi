import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { message } from 'ant-design-vue'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createTestServer } from '../helpers/createTestServer.js'

test('替换认证会话立即清空账号数据，旧 Agent 更新不能写回新目录', async (t) => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  const pinia = createPinia()
  setActivePinia(pinia)
  try {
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
  } finally {
    disposePinia(pinia)
    await server.close()
    delete globalThis.localStorage
  }
})

test('默认选择使用默认标记，不把其他内置角色当作默认助手', async (t) => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  const pinia = createPinia()
  setActivePinia(pinia)
  try {
    const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
    const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
    const agents = [
      { agent_id: 'deep-research', name: '深度研究', is_builtin: true, is_default: false, can_run: true },
      { agent_id: 'default-chatbot', name: '智能助手', is_builtin: true, is_default: true, can_run: true }
    ]
    t.mock.method(agentApi, 'getAgents', async () => ({ agents }))
    t.mock.method(agentApi, 'getAgentDetail', async (id) => ({ agent: agents.find((agent) => agent.agent_id === id) }))
    t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: [] }))
    t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
    const store = useAgentStore()
    await store.initialize()
    assert.equal(store.selectedAgentId, 'default-chatbot')
    assert.equal(store.agents[0].agent_id, 'default-chatbot')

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
  } finally {
    disposePinia(pinia)
    await server.close()
    delete globalThis.localStorage
  }
})

test('默认智能体详情加载失败时仍加载知识库和工具名称', async (t) => {
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  const pinia = createPinia()
  setActivePinia(pinia)
  try {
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
  } finally {
    disposePinia(pinia)
    await server.close()
  }
})

test('并发入口等待目录准备后再继续，重置后可以重新初始化', async (t) => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  const pinia = createPinia()
  setActivePinia(pinia)
  try {
    const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
    const { agentApi, knowledgeBaseApi, toolApi } = await server.ssrLoadModule('/src/apis/index.js')
    let finish
    t.mock.method(
      agentApi,
      'getAgents',
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', async () => ({ knowledge_bases: [] }))
    t.mock.method(toolApi, 'getTools', async () => ({ data: [] }))
    const store = useAgentStore()
    const first = store.initialize()
    let secondReady = false
    const second = store.initialize().then(() => {
      secondReady = true
    })
    await Promise.resolve()
    assert.equal(secondReady, false, '目录响应前第二个入口必须保持等待')
    assert.equal(store.isInitialized, false)
    finish({ agents: [] })
    await Promise.all([first, second])
    assert.equal(store.isInitialized, true)
    assert.equal(secondReady, true)
    const knowledge = [], tools = []
    const directory = []
    t.mock.method(knowledgeBaseApi, 'getAccessibleKnowledgeBases', () => new Promise((resolve) => knowledge.push(resolve)))
    t.mock.method(toolApi, 'getTools', () => new Promise((resolve) => tools.push(resolve)))
    t.mock.method(agentApi, 'getAgents', () => new Promise((resolve) => directory.push(resolve)))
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
    assert.deepEqual(store.agents, [])
    assert.deepEqual(store.availableKnowledgeBases, [])
    assert.deepEqual(store.toolMetadata, [])
    assert.equal(store.isInitialized, false)
    let joinedReady = false
    const joined = store.initialize().then(() => { joinedReady = true })
    await Promise.resolve()
    assert.equal(directory.length, 2, '旧请求 finally 不得丢失新请求的 Owner')
    assert.equal(joinedReady, false)
    directory[1]({ agents: [{ agent_id: 'new-user-agent', is_default: true, can_run: true }] })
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
    const oldSelection = store.selectAgent('old-user-agent')
    store.reset()
    finishDetail({ agent: { id: 'old-user-agent', config_json: { context: { model: 'old-model' } } } })
    await oldSelection
    assert.deepEqual(store.agentDetails, {})
    assert.equal(store.selectedAgentId, null)
  } finally {
    disposePinia(pinia)
    await server.close()
    delete globalThis.localStorage
  }
})
