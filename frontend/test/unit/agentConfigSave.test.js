import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, setActivePinia } from 'pinia'
import { createTestServer } from '../helpers/createTestServer.js'

test('Agent 数字主键与路由身份不同，详情和创建更新删除始终按 agent_id 工作', async (t) => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: { getItem() {}, setItem() {} }
  })
  const server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  setActivePinia(createPinia())
  try {
    const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
    const { agentApi } = await server.ssrLoadModule('/src/apis/index.js')
    const agent = {
      id: 209,
      agent_id: 'preview',
      name: 'Preview',
      can_run: true,
      config_json: { context: { model: 'model-a', tools: ['calculator'] } },
      configurable_items: {
        model: { type: 'str' },
        tools: { type: 'list', options: ['calculator'] }
      }
    }
    const requested = []
    t.mock.method(agentApi, 'getAgents', async () => ({ agents: [agent] }))
    t.mock.method(agentApi, 'getAgentDetail', async (slug) => {
      requested.push(slug)
      return { agent }
    })
    const store = useAgentStore()
    await store.fetchAgents()
    await store.selectAgent('preview')
    assert.equal(store.selectedAgent.agent_id, 'preview')
    assert.equal(store.selectedAgent.id, 209)
    assert.deepEqual(Object.keys(store.agentDetails), ['preview'])
    assert.equal(store.selectedAgent.config_json.context.model, 'model-a')
    assert.deepEqual(store.availableTools, ['calculator'])
    await store.fetchAgentDetail('preview')
    assert.deepEqual(requested, ['preview'], '同一 slug 的详情命中缓存')
    const created = { ...agent, id: 210, agent_id: 'created', name: 'Alpha' }
    t.mock.method(agentApi, 'createAgent', async () => ({ agent: created }))
    await store.createAgent({ name: 'Created' })
    assert.equal(store.selectedAgentId, 'preview', '保存新定义不改变当前对话选择')
    assert.deepEqual(store.agents.map((item) => item.agent_id), ['created', 'preview'])
    await store.selectAgent('created')
    assert.equal(store.selectedAgent.id, 210)
    t.mock.method(agentApi, 'updateAgent', async (slug) => {
      assert.equal(slug, 'created')
      return { agent: { ...created, name: 'Zulu', config_json: { context: { model: 'model-b' } } } }
    })
    await store.updateAgentProfile('created', {})
    assert.equal(store.selectedAgent.config_json.context.model, 'model-b')
    assert.deepEqual(store.agents.map((item) => item.agent_id), ['preview', 'created'])
    t.mock.method(agentApi, 'deleteAgent', async (slug) => assert.equal(slug, 'created'))
    await store.deleteAgent('created')
    assert.deepEqual(store.agents.map((item) => item.agent_id), ['preview'])
    assert.equal(store.selectedAgentId, 'preview')
    assert.equal(store.agentDetails.created, undefined)
  } finally {
    await server.close()
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous)
    else delete globalThis.localStorage
  }
})
