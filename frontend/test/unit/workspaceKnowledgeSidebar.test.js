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

test('角色和部门变化立即关闭旧库预览，旧目录晚到不能覆盖新权限', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  const file = { source: 'knowledge', kb_id: shared.kb_id, file_id: 'doc', path: '/doc.png' }
  const revoke = t.mock.method(window.URL, 'revokeObjectURL', () => {})
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [shared] })
  boundary.getWorkspaceKnowledgeTree = async () => ({ entries: [file], total: 1 })
  boundary.normalizePreviewResponse = async () => ({ previewUrl: 'blob:old' })
  await state.loadKnowledgeBases()
  await state.selectKnowledgeBase(shared)
  await state.handleSelectEntry(file)
  assert.equal(state.selectedEntry.value.file_id, file.file_id)

  const oldTree = Promise.withResolvers()
  boundary.getWorkspaceKnowledgeTree = () => oldTree.promise
  const pending = state.loadKnowledgeEntries(shared)
  const reload = t.mock.method(boundary, 'getAccessibleKnowledgeBases', async () => ({
    knowledge_bases: [owned]
  }))
  boundary.user.accessIdentity = { role: 'user', departmentId: 1 }
  boundary.user.accessIdentity = { role: 'user', departmentId: 2 }
  assert.deepEqual(state.knowledgeBases.value, [])
  assert.equal(state.activeSourceKey.value, 'overview')
  assert.equal(state.previewFile.value, null)
  assert.deepEqual(revoke.mock.calls.map(call => call.arguments[0]), ['blob:old'])
  assert.equal(state.selectedEntry.value, null)
  assert.equal(state.selectedKnowledgeBase.value, null)
  assert.deepEqual(state.knowledgeBreadcrumbItems.value, [])
  oldTree.resolve({ entries: [file] })
  await pending
  await setImmediate()
  assert.deepEqual(state.entries.value, [])
  assert.equal(reload.mock.callCount(), 1)
  assert.deepEqual(state.knowledgeBases.value, [owned])
})

test('从设备页返回文件区时，导航期间撤销的知识库不能再次打开', async (t) => {
  const { state, route, boundary } = await mountWorkspaceView(t)
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [shared] })
  await state.loadKnowledgeBases()
  route.query = { tab: 'devices' }
  const navigation = Promise.withResolvers()
  boundary.router.push = async ({ query }) => {
    await navigation.promise
    route.query = query
  }
  const read = t.mock.method(boundary, 'getWorkspaceKnowledgeTree')
  const opening = state.returnToFiles(state.selectKnowledgeBase, shared)
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [] })
  boundary.user.accessIdentity = { role: 'user', departmentId: 2 }
  await setImmediate()
  navigation.resolve()
  await opening
  assert.equal(read.mock.callCount(), 0)
  assert.equal(state.activeSourceKey.value, 'overview')
})

test('从设备页返回时重新登录，旧导航不再读取个人目录', async (t) => {
  const { state, route, boundary } = await mountWorkspaceView(t)
  route.query = { tab: 'devices' }
  const navigation = Promise.withResolvers()
  boundary.router.push = async ({ query }) => {
    await navigation.promise
    route.query = query
  }
  const read = t.mock.method(boundary, 'getWorkspaceTree')
  const opening = state.returnToFiles(state.selectWorkspacePath, '/agents')
  boundary.user.sessionRevision++
  navigation.resolve()
  await opening
  assert.equal(read.mock.callCount(), 0)
  assert.equal(state.activeSourceKey.value, 'overview')
})

test('切部门时保留个人文件预览，授权读取失败也不重建编辑器', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  await state.loadWorkspacePreview({ name: 'draft.md', path: '/draft.md' })
  const personal = state.previewFile.value
  boundary.getAccessibleKnowledgeBases = async () => { throw new Error('暂时不可用') }
  boundary.user.accessIdentity = { role: 'admin', departmentId: 2 }
  await setImmediate()
  assert.equal(state.knowledgeListStatus.value, 'error')
  assert.equal(state.previewFile.value, personal)
  assert.equal(state.selectedPreviewPath.value, '/draft.md')
})

test('重新登录清空个人文件和选择，旧目录回执不能恢复上个账号的内容', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  await state.selectWorkspacePath('/agents')
  const entry = state.entries.value[0]
  await state.loadWorkspacePreview(entry)
  state.selectedPaths.value = [entry.path]
  const old = Promise.withResolvers()
  boundary.getWorkspaceTree = () => old.promise
  const loading = state.loadWorkspaceEntries('/agents')

  boundary.user.sessionRevision++
  assert.equal(state.previewFile.value, null)
  assert.deepEqual(state.selectedPaths.value, [])
  assert.deepEqual(state.entries.value, [])
  old.resolve({ entries: [entry] })
  await loading
  assert.deepEqual(state.entries.value, [])
  assert.equal(state.activeSourceKey.value, 'overview')
  assert.equal(state.loadingTree.value, false)
})
