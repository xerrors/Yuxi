import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { mountWorkspaceView } from '../helpers/workspaceView.js'

const owned = { kb_id: 'owned', created_by: 'reader', name: '项目文档' }
const shared = { kb_id: 'shared', created_by: 'colleague', name: '共享手册' }

test('重新进入缓存的个人空间刷新可读知识库；失败后可重试，模块缺席与空列表各自呈现', async (t) => {
  const { state, instance, boundary } = await mountWorkspaceView(t)
  t.mock.method(console, 'warn', () => {})
  await setImmediate()
  const activate = async () => {
    for (const hook of instance.a) await hook()
    await setImmediate()
  }
  const failure = (status) => Promise.reject(Object.assign(new Error('HTTP ' + status), { status }))
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [owned, shared, { ...owned, kb_id: 'graph', supports_documents: false }] })
  await activate()
  assert.deepEqual(state.knowledgeBases.value, [owned, shared])
  boundary.getAccessibleKnowledgeBases = () => failure(503)
  await state.loadKnowledgeBases()
  assert.equal(state.knowledgeListStatus.value, 'error')
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [] })
  await state.loadKnowledgeBases()
  assert.equal(state.knowledgeListStatus.value, 'ready')
  assert.deepEqual(state.knowledgeBases.value, [])
  boundary.getAccessibleKnowledgeBases = () => failure(404)
  await state.loadKnowledgeBases()
  assert.equal(state.knowledgeListStatus.value, 'unavailable')
})

test('刷新授权后退出已移除的知识库，早先发出的请求不能把它重新放回侧栏', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  await setImmediate()
  const pending = Promise.withResolvers()
  boundary.getAccessibleKnowledgeBases = () => pending.promise
  state.selectedKnowledgeBase.value = shared
  state.activeSourceKey.value = 'knowledge-base:shared'
  const earlier = state.loadKnowledgeBases()
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [owned] })
  await state.loadKnowledgeBases()
  assert.equal(state.activeSourceKey.value, 'overview')
  assert.equal(state.selectedKnowledgeBase.value, null)
  pending.resolve({ knowledge_bases: [owned, shared] })
  await earlier
  assert.deepEqual(state.knowledgeBases.value, [owned])
})
