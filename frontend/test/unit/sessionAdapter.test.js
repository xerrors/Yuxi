import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createSessionAdapters, normalizeSessionKind, SESSION_KINDS } from '../../src/modules/session/model/sessionAdapter.js'

test('会话类型显式选择适配器，旧 assistant 参数只用于兼容', () => {
  const agentApi = { name: 'agent' }
  const assistantApi = { name: 'assistant' }
  const conversation = () => ({})
  const adapters = createSessionAdapters({ agentApi, assistantApi, assistantConversationApi: { getAssistantConversation: conversation } })

  assert.equal(normalizeSessionKind(undefined), SESSION_KINDS.AGENT)
  assert.equal(normalizeSessionKind(undefined, true), SESSION_KINDS.ASSISTANT)
  assert.equal(adapters.agent.api, agentApi)
  assert.equal(adapters.assistant.api, assistantApi)
  assert.equal(adapters.assistant.items, agentApi)
  assert.deepEqual(adapters.assistant.conversation('thread'), {})
})

test('时间线展示能力由适配器注入，通用会话不识别具体消息类型', () => {
  const adapters = createSessionAdapters({
    agentApi: {},
    assistantApi: {},
    assistantTimeline: {
      isInboxMessage: message => message?.kind === 'mail',
      isCreatedSessionMessage: message => message?.kind === 'created',
      deliveryLabel: message => message?.label || ''
    }
  })

  assert.equal(adapters.agent.timeline.isConversation, false)
  assert.equal(adapters.agent.timeline.isInboxMessage({ kind: 'mail' }), false)
  assert.equal(adapters.assistant.timeline.isConversation, true)
  assert.equal(adapters.assistant.timeline.isInboxMessage({ kind: 'mail' }), true)
  assert.equal(adapters.assistant.timeline.isCreatedSessionMessage({ kind: 'created' }), true)
  assert.equal(adapters.assistant.timeline.deliveryLabel({ label: '已送达' }), '已送达')
})

test('流事件交付刷新由适配器声明，通用流处理不识别工具名', () => {
  const adapters = createSessionAdapters({
    agentApi: {},
    assistantApi: {},
    assistantEventPolicy: {
      refreshConversationAfterTool: ({ call }) => call?.name === 'deliver'
    }
  })

  assert.equal(adapters.agent.eventPolicy.refreshConversationAfterTool({ call: { name: 'deliver' } }), false)
  assert.equal(adapters.assistant.eventPolicy.refreshConversationAfterTool({ call: { name: 'deliver' } }), true)
})
