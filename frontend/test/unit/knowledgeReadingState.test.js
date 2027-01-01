import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createRenderer, h, nextTick, ref, ssrContextKey, toRaw } from 'vue'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'

/** 加载完整 SFC 与实际 Pinia store；轻量渲染宿主只替代 DOM。 */
async function setup(t, { knowledgeEnabled } = {}) {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  const pinia = createPinia()
  setActivePinia(pinia)
  const router = createRouter({ history: createMemoryHistory(), routes: [] })
  const renderer = createRenderer({
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
    insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
    parentNode: () => null, nextSibling: () => null
  })
  const apps = []
  const mount = async (path, props = {}) => {
    const { default: component } = await server.ssrLoadModule(path)
    const app = renderer.createApp({ ...component, render: () => h('div') }, props)
    app.use(pinia).use(router)
    app.provide(ssrContextKey, { modules: new Set() })
    if (knowledgeEnabled) app.provide('knowledgeEnabled', knowledgeEnabled)
    app.mount({})
    apps.push(app)
    return { app, props: app._instance.props, state: toRaw(app._instance.setupState) }
  }
  t.after(async () => {
    for (const app of apps) if (app._instance) app.unmount()
    disposePinia(pinia)
    await server.close()
    delete globalThis.localStorage
  })
  const api = await server.ssrLoadModule('/src/apis/knowledge_api.js')
  return { server, pinia, router, mount, ...api }
}

/** 装配详情页面与检索配置组件，外部请求留给各竞态场景控制。 */
async function setupEditPage(t) {
  const fixture = await setup(t)
  const { server, pinia, router, mount, knowledgeBaseApi, queryApi, typeApi } = fixture
  globalThis.document = { addEventListener() {}, removeEventListener() {} }
  t.after(() => { delete globalThis.document })
  const { message } = await import('ant-design-vue')
  t.mock.method(message, 'success', () => {})
  const { departmentApi } = await server.ssrLoadModule('/src/apis/department_api.js')
  const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')
  t.mock.method(departmentApi, 'getDepartments', async () => [])
  t.mock.method(authApi, 'getUserAccessOptions', async () => [])
  t.mock.method(typeApi, 'getChunkPresets', async () => ({ options: [] }))
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async (id) => ({
    kb_id: id, kb_type: 'milvus', name: id, supports_documents: true,
    supports_document_read: true, can_manage: true, additional_params: {}, stats: {}
  }))
  t.mock.method(queryApi, 'getKnowledgeBaseQueryParams', async () => ({
    params: { options: [{ key: 'final_top_k', default: 3 }] }
  }))
  const { useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/model/knowledgeBase.js')
  const store = useKnowledgeBaseStore(pinia)
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js')
  const user = useUserStore(pinia)
  user.applySession({ role: 'admin', access_token: 'fixture' })
  router.addRoute({ path: '/knowledge/:kbId', component: { render: () => h('div') } })
  await router.push('/knowledge/A')
  const { state, app } = await mount('/src/pages/KnowledgeBaseInfoView.vue')
  const panel = await mount('/src/modules/knowledge/ui/SearchConfigPanel.vue', { kbId: 'A' })
  await setImmediate()
  state.showEditModal()
  state.editFormRef.value = { validate: async () => {} }
  state.searchConfigPanelRef.value = panel.state
  state.editForm.name = 'edited A'
  state.editShareConfig.value.read_scope = { access_level: 'user', department_ids: [], user_uids: ['reader-A'] }
  panel.state.meta.final_top_k = 5
  return { ...fixture, app, store, state, panel, departmentApi, authApi, user }
}

test('知识库配置打开基础信息时不读取用户和部门目录', async (t) => {
  const { departmentApi, authApi } = await setupEditPage(t)
  assert.equal(authApi.getUserAccessOptions.mock.callCount(), 0)
  assert.equal(departmentApi.getDepartments.mock.callCount(), 0)
})

test('知识库配置切换部门后读取失败不能沿用旧权限，普通用户不请求管理接口', async (t) => {
  const { server, state, store, user } = await setupEditPage(t)
  const read = t.mock.method(store, 'openKnowledgeBase', async () => false)
  await refreshProfile(server, user, { department_id: 7 })
  await setImmediate()
  assert.equal(read.mock.callCount(), 1)
  assert.equal(state.editModalVisible.value, false)
  assert.equal(state.canManageKnowledgeBase.value, false)
  await refreshProfile(server, user, { role: 'user' })
  await setImmediate()
  assert.equal(read.mock.callCount(), 1)
})

test('知识库配置快速往返同一个库时，旧响应不能提前打开编辑链接', async (t) => {
  const { state, router, knowledgeBaseApi } = await setupEditPage(t)
  const pending = []
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', (id) => new Promise((resolve) => {
    pending.push(() => resolve({ kb_id: id, can_manage: false, supports_document_read: true }))
  }))
  for (const target of ['B', 'A', 'B', 'A?action=edit']) {
    await router.push('/knowledge/' + target)
    await setImmediate()
  }
  pending[1]()
  await setImmediate()
  assert.equal(state.editModalVisible.value, false)
  for (const finish of pending) finish()
  await setImmediate()
  assert.equal(state.editModalVisible.value, false)
})

test('知识库配置等待检索保存时失去管理权限，清空草稿且不再提交共享配置', async (t) => {
  const { state, store, knowledgeBaseApi, queryApi } = await setupEditPage(t)
  let release
  t.mock.method(queryApi, 'updateKnowledgeBaseQueryParams', () => new Promise((resolve) => { release = resolve }))
  const update = t.mock.method(knowledgeBaseApi, 'updateKnowledgeBase', async () => ({}))
  const saving = state.handleEditSubmit()
  await setImmediate()
  store.knowledgeBase.can_manage = false
  release({ message: 'success' })
  await saving
  assert.equal(update.mock.callCount(), 0)
  assert.equal(state.editModalVisible.value, false)
  assert.equal(state.editForm.name, '')
  assert.deepEqual(state.editShareConfig.value.read_scope.user_uids, [])
})

test('检索保存期间关闭配置再重开或离开详情页，不再发出旧草稿的后续写入', async (t) => {
  for (const action of ['reopen', 'unmount']) {
    await t.test(action, async (t) => {
      const { state, app, store, queryApi, knowledgeBaseApi } = await setupEditPage(t)
      const response = Promise.withResolvers()
      const search = t.mock.method(queryApi, 'updateKnowledgeBaseQueryParams', () => response.promise)
      const update = t.mock.method(knowledgeBaseApi, 'updateKnowledgeBase', async () => ({}))
      const saving = state.handleEditSubmit()
      await setImmediate()
      assert.equal(search.mock.callCount(), 1)
      if (action === 'unmount') {
        app.unmount()
        assert.equal(store.kbId, null)
      } else {
        state.editModalVisible.value = false
        state.showEditModal()
      }
      response.resolve({ message: 'success' })
      await saving
      assert.equal(update.mock.callCount(), 0)
    })
  }
})

test('关闭配置只离开没有详情页的当前知识库，旧弹窗不能带走新页面', async (t) => {
  const { state, store, router } = await setupEditPage(t)
  const navigate = t.mock.method(router, 'push', async () => {})
  state.editModalVisible.value = false
  state.handleEditModalAfterClose()
  assert.equal(navigate.mock.callCount(), 0)

  store.knowledgeBase.supports_document_read = false
  state.showEditModal()
  state.handleEditModalAfterClose()
  assert.equal(navigate.mock.callCount(), 0)
  store.knowledgeBase.can_manage = false
  await nextTick()
  state.handleEditModalAfterClose()
  assert.deepEqual(navigate.mock.calls[0].arguments[0], { path: '/extensions', query: { tab: 'knowledge' } })
})

for (const phase of ['validation', 'query-save', 'base-save']) {
  test(`父配置在 ${phase} 期间切库，不写入新库或释放新库读取锁`, async (t) => {
    const { router, state, store, knowledgeBaseApi, queryApi } = await setupEditPage(t)
    let release
    const hold = () => new Promise((resolve) => { release = resolve })
    if (phase === 'validation') state.editFormRef.value.validate = hold
    const writes = []
    t.mock.method(queryApi, 'updateKnowledgeBaseQueryParams', async () =>
      phase === 'query-save' ? hold() : { message: 'success' }
    )
    t.mock.method(knowledgeBaseApi, 'updateKnowledgeBase', async (id, data) => {
      writes.push({ id, data })
      if (phase === 'base-save') await hold()
      return {}
    })
    const saving = state.handleEditSubmit()
    await setImmediate()
    assert.equal(typeof release, 'function')
    await router.push('/knowledge/B')
    await setImmediate()
    assert.equal(state.editModalVisible.value, false)
    assert.equal(state.editForm.name, '')
    assert.deepEqual(state.editShareConfig.value.read_scope.user_uids, [])
    let finishB
    t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', () => new Promise((resolve) => { finishB = resolve }))
    const readingB = store.getKnowledgeBaseInfo('B')
    release({ message: 'success' })
    await saving
    assert.equal(writes.some(({ id }) => id === 'B'), false, 'A 的名称或权限不能写入 B')
    assert.equal(writes.length, phase === 'base-save' ? 1 : 0)
    if (writes.length) {
      assert.equal(writes[0].id, 'A')
      assert.equal(writes[0].data.name, 'edited A')
      assert.deepEqual(writes[0].data.share_config.read_scope.user_uids, ['reader-A'])
    }
    assert.equal(store.state.lock, true, 'A 的迟到响应不能释放 B 的读取锁')
    finishB({ kb_id: 'B', name: 'B' })
    await readingB
    assert.equal(store.knowledgeBase.kb_id, 'B')
  })
}

test('父配置保存固定提交时名称和权限，等待检索保存时的新草稿不混入提交', async (t) => {
  const { state, knowledgeBaseApi, queryApi } = await setupEditPage(t)
  let release
  t.mock.method(queryApi, 'updateKnowledgeBaseQueryParams', () => new Promise((resolve) => { release = resolve }))
  const writes = []
  t.mock.method(knowledgeBaseApi, 'updateKnowledgeBase', async (id, data) => { writes.push({ id, data }); return {} })
  const saving = state.handleEditSubmit()
  await setImmediate()
  state.editForm.name = 'new draft'
  state.editShareConfig.value.read_scope.user_uids.push('later-reader')
  release({ message: 'success' })
  await saving
  assert.equal(writes[0].id, 'A')
  assert.equal(writes[0].data.name, 'edited A')
  assert.deepEqual(writes[0].data.share_config.read_scope.user_uids, ['reader-A'])
  assert.deepEqual(state.editShareConfig.value.read_scope.user_uids, ['reader-A', 'later-reader'])
})

test('检索面板跨知识库读取各自保存参数，不发送前库的覆盖值', async (t) => {
  const { server, pinia, mount, queryApi, knowledgeBaseApi } = await setup(t)
  const defaults = { A: { final_top_k: 3 }, B: { final_top_k: 20 } }
  t.mock.method(queryApi, 'getKnowledgeBaseQueryParams', async (id) => ({ params: { options: [{ key: 'final_top_k', default: defaults[id].final_top_k }] } }))
  t.mock.method(queryApi, 'getSampleQuestions', async () => ({ questions: [] }))
  t.mock.method(knowledgeBaseApi, 'getKnowledgeBaseInfo', async (id) => ({ kb_id: id }))
  t.mock.method(queryApi, 'queryTest', async (id, query, options = {}) => [{ content: `${query}:${{ ...defaults[id], ...options }.final_top_k}` }])
  const { useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/model/knowledgeBase.js')
  const store = useKnowledgeBaseStore(pinia)
  store.kbId = 'A'
  await store.getKnowledgeBaseInfo('A')
  const { state } = await mount('/src/modules/knowledge/ui/QuerySection.vue')
  await setImmediate()
  state.queryText.value = '结果数量'
  await state.onQuery()
  assert.equal(state.queryResult.value[0].content, '结果数量:3')
  store.kbId = 'B'
  await store.getKnowledgeBaseInfo('B')
  await nextTick()
  await state.onQuery()
  assert.equal(state.queryResult.value[0].content, '结果数量:20')
  store.stopAutoRefresh()
})

test('历史引用保留原文和摘录弹窗，正文或标注变化时关闭', async (t) => {
  const { server, mount } = await setup(t)
  const { useTurnReferencesStore } = await server.ssrLoadModule('/src/modules/session/model/turnReferences.js')
  const entry = useTurnReferencesStore().getEntry('thread', 'turn')
  entry.references = {
    sources: [
      { id: 'document', kind: 'knowledge', kb_id: 'feishu', file_id: 'node', supports_documents: false, supports_document_read: true },
      { id: 'snippet', kind: 'knowledge', kb_id: 'dify', file_id: 'source', supports_documents: false, supports_document_read: false }
    ],
    citations: [{ source_id: 'document' }, { source_id: 'snippet', quote: '摘要' }]
  }
  const message = { id: 'answer', phase: 'final_answer', turn_id: 'turn', content: '历史回答' }
  const { props, state } = await mount('/src/modules/session/ui/ReferenceAnnotatedAnswer.vue', {
    threadId: 'thread', message, content: message.content
  })
  state.openReference(state.citations.value[0])
  // 后续回答的流式增量会重建历史消息对象。
  props.message = { ...message }
  await nextTick()
  assert.equal(state.fileOpen.value, true)
  state.openReference(state.citations.value[1])
  props.message = { ...message }
  assert.equal(state.fileOpen.value, false)
  assert.equal(state.snippetOpen.value, true)
  entry.visible = false
  assert.equal(state.snippetOpen.value, false)
  entry.visible = true
  state.openReference(state.citations.value[1])
  props.message = { ...message, turn_id: 'other' }
  assert.equal(state.snippetOpen.value, false)
  props.message = message
  state.openReference(state.citations.value[0])
  props.content = '替换后的回答'
  assert.equal(state.fileOpen.value, false)
  state.openReference(state.citations.value[1])
  entry.references = null
  assert.equal(state.selected.value, null)
})

test('检索测试保留生产片段的分数、高亮和文件定位', async (t) => {
  const { server, pinia, mount, queryApi } = await setup(t)
  t.mock.method(queryApi, 'getSampleQuestions', async () => ({ questions: [] }))
  t.mock.method(queryApi, 'queryTest', async () => [{
    kb_id: 'kb', file_id: 'file', id: 'chunk', content: '命中正文',
    metadata: { source: 'guide.md', score: 0, score_type: 'cosine', rerank_score: 0.9, highlights: [[{ text: '命中', matched: true }]], start_line: 7, end_line: 9 }
  }])
  const { useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/model/knowledgeBase.js')
  useKnowledgeBaseStore(pinia).knowledgeBase = { kb_id: 'kb' }
  const { state } = await mount('/src/modules/knowledge/ui/QuerySection.vue')
  state.queryText.value = '命中'
  await state.onQuery()
  const chunk = state.queryResult.value[0]
  assert.equal(chunk.score, 0)
  assert.equal(chunk.score_type, 'cosine')
  assert.equal(chunk.rerank_score, 0.9)
  assert.deepEqual(chunk.highlights, [[{ text: '命中', matched: true }]])
  state.selectChunk(chunk)
  assert.deepEqual([state.selectedChunk.value.metadata.file_id, state.selectedChunk.value.metadata.chunk_id, state.selectedChunk.value.metadata.start_line], ['file', 'chunk', 7])
})

test('文件搜索命中所属库优先于查询参数，普通读者只能打开可读原文', async (t) => {
  const knowledgeEnabled = ref(false)
  const { server, pinia, mount } = await setup(t, { knowledgeEnabled })
  const { useKnowledgeBaseStore } = await server.ssrLoadModule('/src/modules/knowledge/index.js')
  useKnowledgeBaseStore(pinia).knowledgeBases = [
    { kb_id: 'A', supports_document_read: false },
    { kb_id: 'B', supports_document_read: true, supports_documents: true }
  ]
  const file = { file_id: 'shared', filename: '公开说明.md' }
  const result = { files: [file, { ...file, kb_id: 'B' }] }
  const { state } = await mount('/src/modules/session/ui/tools/renderers/SearchFileTool.vue', {
    toolCall: { name: 'search_file', args: { kb_id: 'A' }, result: [{ type: 'input_text', text: JSON.stringify(result) }] }
  })
  const [unreadable, readable] = state.files.value
  state.openDocument(readable)
  assert.equal(state.modalOpen.value, false, '部署关闭知识库时，历史搜索结果不能打开原文')
  knowledgeEnabled.value = null
  state.openDocument(readable)
  assert.equal(state.modalOpen.value, false, '等待部署能力发现时不能请求原文')
  knowledgeEnabled.value = true
  state.openDocument(unreadable)
  assert.equal(state.modalOpen.value, false)
  state.openDocument(readable)
  assert.equal(state.modalOpen.value, true)
  const selected = state.selectedDocument.value
  assert.deepEqual([selected.kb_id, selected.file_id], ['B', 'shared'])
  const { state: modal } = await mount('/src/modules/knowledge/ui/KbDocumentModal.vue', { document: selected })
  assert.equal(modal.useFileDetail.value, false)
})

test('多库同名片段打开各自原文，能力不足或缺少身份时保留片段预览', async (t) => {
  const { server, pinia, mount } = await setup(t)
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
  const user = useUserStore(pinia)

  async function checkReaderByRole(document, id) {
    const { state } = await mount('/src/modules/knowledge/ui/KbDocumentModal.vue', { document })
    assert.equal(state.useFileDetail.value, false, '普通用户使用只读原文接口')
    await refreshProfile(server, user, { role: 'admin' })
    assert.equal(state.useFileDetail.value, id === 'A', '管理员仅在本地库保留完整文件详情')
    await refreshProfile(server, user, { role: 'user' })
  }

  const { state } = await mount('/src/modules/knowledge/ui/KbResultGroupedList.vue', {
    chunks: [
      { kb_id: 'A', file_id: 'same', content: 'A正文', supports_documents: true, supports_document_read: true, metadata: { source: '同名.md', start_line: 7, end_line: 9 } },
      { kb_id: 'B', file_id: 'same', content: 'B正文', supports_document_read: true, metadata: { source: '同名.md', start_line: 20, end_line: 22 } },
      { kb_id: 'readonly', file_id: 'same', content: '仅检索', supports_document_read: false, metadata: { source: '外部.md' } },
      { kb_id: 'missing', content: '无文件身份', supports_document_read: true }
    ]
  })
  for (const [id, start] of [['A', 7], ['B', 20]]) {
    const group = state.fileGroupList.value.find((item) => item.kb_id === id)
    state.openFileChunksModal(group)
    state.openDocument(group, group.chunks[0])
    assert.equal(state.chunksModalVisible.value, false)
    assert.equal(state.documentOpen.value, true)
    assert.deepEqual([state.selectedDocument.value.kb_id, state.selectedDocument.value.file_id, state.selectedDocument.value.start_line], [id, 'same', start])
    assert.equal(state.selectedDocument.value.supports_documents, id === 'A')
    await checkReaderByRole(state.selectedDocument.value, id)
    state.documentOpen.value = false
  }
  for (const id of ['readonly', 'missing']) {
    const group = state.fileGroupList.value.find((item) => item.kb_id === id)
    state.openDocument(group, group.chunks[0])
    assert.equal(state.documentOpen.value, false)
  }
})

test('回答栏交给侧栏的来源保留原文能力，服务端清空来源后不再显示旧摘录', async (t) => {
  const { server, pinia, mount } = await setup(t)
  const { useTurnReferencesStore } = await server.ssrLoadModule('/src/modules/session/model/turnReferences.js')
  const entry = useTurnReferencesStore(pinia).getEntry('thread', 'turn')
  entry.loaded = true
  entry.sources = [
    { kind: 'knowledge', kb_id: 'docs', file_id: 'manual', content: '正文', title: '指南', start_line: 7, supports_document_read: true, supports_documents: false },
    { kind: 'web', title: '网页' }
  ]
  let opened
  const { state } = await mount('/src/modules/session/ui/RefsComponent.vue', {
    threadId: 'thread',
    message: { phase: 'final_answer', turn_id: 'turn' },
    sources: { knowledgeChunks: [{ content: '旧摘录' }] },
    onOpenRefs: (sources) => { opened = sources }
  })
  state.openSourcesPanel()
  const [chunk] = opened.knowledgeChunks
  assert.deepEqual([chunk.supports_document_read, chunk.supports_documents, chunk.metadata.start_line], [true, false, 7])
  assert.deepEqual(opened.webSources, [entry.sources[1]])
  entry.sources = []
  assert.equal(state.sourceCount.value, 0)
})

/** 控制每轮来源的返回时间，验证不同视图共享读取和迟到响应的归属。 */
async function setupReferenceReads(t) {
  const fixture = await setup(t)
  const { agentApi } = await fixture.server.ssrLoadModule('/src/apis/index.js')
  const reads = []
  t.mock.method(agentApi, 'getTurnReferences', (threadId, turnId) => {
    const request = Promise.withResolvers()
    reads.push({ threadId, turnId, ...request })
    return request.promise
  })
  return { ...fixture, reads, agentApi }
}

test('可见回答和侧栏只读取一次来源，权限变化后隐藏页等待恢复，旧摘录不回退', async (t) => {
  const { server, mount, reads } = await setupReferenceReads(t)
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js')
  const user = useUserStore()
  user.applySession({ access_token: 'test', role: 'user', department_id: 1 })
  const web = { kind: 'web', title: '网页' }
  const source = { id: 's1', kind: 'knowledge', kb_id: 'old', content: '已撤权摘录' }
  const message = { phase: 'final_answer', turn_id: 'turn' }
  const props = {
    active: true, threadId: 'thread',
    sources: { knowledgeChunks: [source], webSources: [web] }
  }
  const answer = await mount('/src/modules/session/ui/RefsComponent.vue', { ...props, message })
  const annotation = await mount('/src/modules/session/ui/ReferenceAnnotatedAnswer.vue', {
    threadId: 'thread', message
  })
  const panel = await mount('/src/modules/session/ui/workspace/TurnSourcesPanel.vue', {
    ...props, turnId: 'turn'
  })
  assert.equal(reads.length, 1)
  reads[0].resolve({
    sources: [source, web],
    references: { sources: [source], citations: [{ source_id: 's1', quote: '旧摘录' }] }
  })
  await setImmediate()
  annotation.state.openReference(annotation.state.citations.value[0])
  assert.equal(annotation.state.snippetOpen.value, true)
  assert.equal(answer.state.sourceCount.value, 2)
  assert.equal(panel.state.displayedSources.value.knowledgeChunks.length, 1)
  answer.props.active = panel.props.active = false
  await refreshProfile(server, user, { department_id: 2 })
  assert.deepEqual(annotation.state.citations.value, [])
  assert.equal(annotation.state.snippetOpen.value, false)
  assert.equal(annotation.state.selected.value, null)
  for (const { state } of [answer, panel]) {
    assert.deepEqual(state.displayedSources.value.knowledgeChunks, [])
    assert.deepEqual(state.displayedSources.value.webSources, [web])
  }
  await nextTick()
  assert.equal(reads.length, 1)
  panel.props.active = true
  await nextTick()
  assert.equal(reads.length, 2)
  answer.props.active = true
  await nextTick()
  assert.equal(reads.length, 2)
  reads[1].resolve({ sources: [web] })
  await setImmediate()
  assert.equal(answer.state.sourceCount.value, 1)
  assert.deepEqual(panel.state.displayedSources.value.knowledgeChunks, [])
  panel.props.active = false
  await refreshProfile(server, user, { role: 'admin' })
  await nextTick()
  assert.equal(reads.length, 3)
  reads[2].reject(new Error('来源不可用'))
  await setImmediate()
  assert.deepEqual(answer.state.displayedSources.value.knowledgeChunks, [])
  const retry = answer.state.loadEntry()
  reads[3].resolve({ sources: [web, source] })
  await retry
  assert.equal(answer.state.sourceCount.value, 2)
})

test('重开来源只复查当前轮的知识权限，失败和迟到标注不能恢复旧摘录', async (t) => {
  const { mount, reads, agentApi } = await setupReferenceReads(t)
  const annotation = Promise.withResolvers()
  t.mock.method(agentApi, 'annotateTurnReferences', () => annotation.promise)
  const web = { kind: 'web', title: '保留的网页' }
  const kb = { id: 's1', kind: 'knowledge', kb_id: 'shared', content: '共享摘录' }
  const message = { phase: 'final_answer', turn_id: 'first', content: '原回答' }
  const answer = await mount('/src/modules/session/ui/RefsComponent.vue', { threadId: 'thread', message })
  reads[0].resolve({ available: true, sources: [kb, web] })
  await setImmediate()
  const pending = answer.state.annotateSources()
  answer.props.active = false
  await nextTick()
  answer.props.active = true
  await nextTick()
  assert.equal(reads.length, 1, '恢复时间线不应重查历史回答')

  const panel = await mount('/src/modules/session/ui/workspace/TurnSourcesPanel.vue', {
    active: true, threadId: 'thread', turnId: 'first', sources: { knowledgeChunks: [kb] }
  })
  assert.equal(reads.length, 2)
  assert.deepEqual(panel.state.displayedSources.value, { knowledgeChunks: [], webSources: [web] })
  panel.props.active = false
  await nextTick()
  panel.props.active = true
  await nextTick()
  assert.equal(reads.length, 2, '重开同一面板共用在途读取')
  reads[1].reject(new Error('暂时无法读取'))
  await setImmediate()
  annotation.resolve({ sources: [kb], citations: [] })
  await pending
  assert.equal(answer.state.referenceEntry.value.references, null)
  assert.deepEqual(panel.state.displayedSources.value, { knowledgeChunks: [], webSources: [web] })
  assert.equal(panel.state.entryError.value, '暂时无法读取')

  const retry = panel.state.loadEntry()
  panel.props.turnId = 'second'
  await nextTick()
  reads[3].resolve({ sources: [web] })
  reads[2].resolve({ sources: [kb, web], references: { sources: [kb], citations: [{ source_id: 's1' }] } })
  await retry
  assert.deepEqual(panel.state.displayedSources.value.knowledgeChunks, [])
  assert.equal(answer.state.referenceEntry.value.references.sources[0].kb_id, 'shared')
  panel.props.turnId = 'first'
  await nextTick()
  assert.deepEqual(reads.map(({ turnId }) => turnId), ['first', 'first', 'first', 'second', 'first'])
  assert.equal(answer.state.referenceEntry.value.references, null)
  reads[4].resolve({ sources: [web] })
  await setImmediate()
  assert.deepEqual(answer.state.displayedSources.value, { knowledgeChunks: [], webSources: [web] })
  assert.equal(message.content, '原回答')
  panel.props.turnId = 'second'
  await nextTick()
  assert.equal(reads.length, 5, '纯网页来源切换标签时使用缓存')
})

for (const first of ['复查', '标注']) {
  test(`来源复查与标注并发，${first}先返回时只提交一次标注并显示当前可读结果`, async (t) => {
    const { mount, reads, agentApi } = await setupReferenceReads(t)
    const annotation = Promise.withResolvers()
    const submit = t.mock.method(agentApi, 'annotateTurnReferences', () => annotation.promise)
    const kb = { id: 's1', kind: 'knowledge', kb_id: 'shared', content: '本轮摘录' }
    const answer = await mount('/src/modules/session/ui/RefsComponent.vue', {
      threadId: 'thread', message: { phase: 'final_answer', turn_id: 'first' }
    })
    const entry = answer.state.referenceEntry
    const unmarked = { available: true, sources: [kb], references: null }
    reads[0].resolve(unmarked)
    await setImmediate()
    const pending = answer.state.annotateSources()
    await mount('/src/modules/session/ui/workspace/TurnSourcesPanel.vue', {
      active: true, threadId: 'thread', turnId: 'first'
    })
    const finish = () => annotation.resolve({ sources: [{ ...kb, content: '过期摘录' }], citations: [] })
    if (first === '标注') finish()
    await setImmediate()
    assert.equal(entry.value.references, null)
    reads[1].resolve(unmarked)
    await setImmediate()
    assert.equal(entry.value.annotating, true)
    void answer.state.annotateSources()
    assert.equal(submit.mock.callCount(), 1)
    if (first === '复查') finish()
    await setImmediate()
    assert.equal(reads.length, 3)
    const references = { sources: [kb], citations: [{ source_id: 's1' }] }
    reads[2].resolve({ ...unmarked, references })
    await pending
    assert.deepEqual(entry.value.references, references)
    assert.equal(entry.value.annotating, false)
  })
}

test('撤权后不保留摘录，同一身份恢复共享后能重开来源', async (t) => {
  const { mount, reads } = await setupReferenceReads(t)
  const kb = { id: 's1', kind: 'knowledge', kb_id: 'shared', content: '共享摘录' }
  const answer = await mount('/src/modules/session/ui/RefsComponent.vue', {
    threadId: 'thread', message: { phase: 'final_answer', turn_id: 'first' }
  })
  reads[0].resolve({ sources: [kb] })
  await setImmediate()
  const panel = await mount('/src/modules/session/ui/workspace/TurnSourcesPanel.vue', {
    active: true, threadId: 'thread', turnId: 'first'
  })
  reads[1].resolve({ sources: [], available: false })
  await setImmediate()
  assert.equal(answer.state.sourceCount.value, 0)
  assert.deepEqual(panel.state.displayedSources.value.knowledgeChunks, [])
  assert.equal(answer.state.canOpenSources.value, true)
  panel.props.active = false
  await nextTick()
  panel.props.active = true
  await nextTick()
  assert.equal(reads.length, 3)
  reads[2].resolve({ sources: [{ ...kb, content: '重新共享的摘录' }] })
  await setImmediate()
  assert.equal(panel.state.displayedSources.value.knowledgeChunks[0].content, '重新共享的摘录')
})

test('没有轮次的旧来源按当前可见库名更新，保留网页和历史记录', async (t) => {
  const { server, mount } = await setup(t)
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js')
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const user = useUserStore()
  user.applySession({ access_token: 'test', role: 'user', department_id: 1 })
  const agents = useAgentStore()
  let reads = 0
  agents.availableKnowledgeBases = [{ get name() { reads++; return '部门库' } }, { name: '公开库' }]
  const restricted = { kb_name: '部门库', content: '部门摘录' }
  const shared = { kb_name: '公开库', content: '公开摘录' }
  const sources = { knowledgeChunks: [restricted, shared], webSources: [{ title: '网页' }] }
  const { state } = await mount('/src/modules/session/ui/workspace/TurnSourcesPanel.vue', {
    active: true, threadId: 'legacy', sources
  })
  const answer = await mount('/src/modules/session/ui/RefsComponent.vue', {
    threadId: 'legacy', message: { phase: 'final_answer' }, sources
  })
  assert.deepEqual(state.displayedSources.value, sources)
  assert.deepEqual(answer.state.displayedSources.value, sources)
  assert.equal(reads, 1)
  await refreshProfile(server, user, { department_id: 2 })
  assert.deepEqual(state.displayedSources.value.knowledgeChunks, [])
  assert.deepEqual(answer.state.displayedSources.value.knowledgeChunks, [])
  agents.availableKnowledgeBases = [{ name: '公开库' }]
  assert.deepEqual(state.displayedSources.value.knowledgeChunks, [shared])
  assert.deepEqual(state.displayedSources.value.webSources, sources.webSources)
  assert.equal(sources.knowledgeChunks.length, 2)
})

test('知识库关闭后历史检索片段仍可查看，不能请求原文', async (t) => {
  const knowledgeEnabled = ref(false)
  const { mount } = await setup(t, { knowledgeEnabled })
  const { state } = await mount('/src/modules/knowledge/ui/KbResultGroupedList.vue', {
    chunks: [{ kb_id: 'docs', file_id: 'manual', content: '已保存的摘录', supports_document_read: true }]
  })
  const [group] = state.fileGroupList.value
  state.openFileChunksModal(group)
  state.openDocument(group, group.chunks[0])
  assert.equal(state.chunksModalVisible.value, true)
  assert.equal(state.documentOpen.value, false)
  knowledgeEnabled.value = null
  assert.equal(state.canReadDocument(state.selectedFileGroup.value), false)
  knowledgeEnabled.value = true
  assert.equal(state.canReadDocument(state.fileGroupList.value[0]), true)
})

test('正文阅读从引用行开始，窗口内容保留缩进', async (t) => {
  const { mount, queryApi } = await setup(t)
  const offsets = []
  t.mock.method(queryApi, 'openDocument', async (kb, file, offset) => {
    offsets.push(offset)
    return { start_line: offset + 1, end_line: offset + 1, content: `${offset + 1}\t  原文`, total_lines: 100 }
  })
  const { state } = await mount('/src/modules/knowledge/ui/ExternalDocumentReader.vue', { kbId: 'kb', fileId: 'file', startLine: 40, endLine: 41 })
  await setImmediate()
  assert.deepEqual(offsets, [39])
  assert.equal(state.lines.value[0].text, '  原文')
})

test('检索配置保存只确认提交快照，等待期间的新草稿仍可继续保存', async (t) => {
  const { mount, queryApi } = await setup(t)
  t.mock.method(queryApi, 'getKnowledgeBaseQueryParams', async () => ({
    params: { options: [{ key: 'final_top_k', default: 3 }] }
  }))
  const pending = []
  const saved = []
  const emitted = []
  t.mock.method(queryApi, 'updateKnowledgeBaseQueryParams', (id, payload) => {
    saved.push({ id, payload })
    return new Promise((resolve) => pending.push(resolve))
  })
  const { state } = await mount('/src/modules/knowledge/ui/SearchConfigPanel.vue', {
    kbId: 'A', onSave: (payload) => emitted.push(payload)
  })
  await setImmediate()
  state.meta.final_top_k = 5
  const firstSave = state.save({ notify: false })
  state.meta.final_top_k = 20
  pending.shift()({ message: 'success' })
  assert.equal(await firstSave, true)
  assert.equal(saved[0].payload.final_top_k, 5)
  assert.equal(state.meta.final_top_k, 20)
  assert.equal(state.hasChanges(), true, '迟到保存响应不能把未提交的新草稿标记为已保存')
  assert.equal(emitted[0].final_top_k, 5)
  const secondSave = state.save({ notify: false })
  pending.shift()({ message: 'success' })
  assert.equal(await secondSave, true)
  assert.equal(saved[1].payload.final_top_k, 20)
  assert.equal(state.hasChanges(), false)
})

test('切库销毁旧配置草稿，旧加载和保存响应不能污染新实例', async (t) => {
  const { mount, queryApi } = await setup(t)
  const loads = []
  const saves = []
  t.mock.method(queryApi, 'getKnowledgeBaseQueryParams', (id) =>
    new Promise((resolve) => loads.push({ id, resolve }))
  )
  t.mock.method(queryApi, 'updateKnowledgeBaseQueryParams', (id, payload) =>
    new Promise((resolve) => saves.push({ id, payload, resolve }))
  )
  const path = '/src/modules/knowledge/ui/SearchConfigPanel.vue'
  const old = await mount(path, { kbId: 'A' })
  loads.shift().resolve({ params: { options: [{ key: 'final_top_k', default: 3 }] } })
  await setImmediate()
  old.state.meta.final_top_k = 5
  const oldSave = old.state.save({ notify: false })
  const oldReload = old.state.loadQueryParams()
  old.app.unmount()
  const current = await mount(path, { kbId: 'B' })
  loads.pop().resolve({ params: { options: [{ key: 'final_top_k', default: 20 }] } })
  await setImmediate()
  current.state.meta.final_top_k = 21
  loads.shift().resolve({ params: { options: [{ key: 'final_top_k', default: 3 }] } })
  saves[0].resolve({ message: 'success' })
  await Promise.all([oldSave, oldReload])
  assert.equal(current.state.meta.final_top_k, 21)
  assert.equal(current.state.hasChanges(), true)
  assert.equal(saves[0].id, 'A')
  assert.equal(saves[0].payload.final_top_k, 5)
  const newSave = current.state.save({ notify: false })
  saves[1].resolve({ message: 'success' })
  await newSave
  assert.equal(saves[1].id, 'B')
  assert.equal(saves[1].payload.final_top_k, 21)
})

/** 记录调度回调，不启动真实计时器。 */
function clock(t) {
  const timers = new Map()
  let sequence = 0
  globalThis.window = {
    setTimeout: (callback) => { timers.set(++sequence, callback); return sequence },
    setInterval: (callback) => { timers.set(++sequence, callback); return sequence },
    clearTimeout: (id) => timers.delete(id),
    clearInterval: (id) => timers.delete(id)
  }
  t.after(() => { delete globalThis.window })
  return timers
}

test('评估面板在读取中卸载，迟到响应不得重新启动轮询或更新结果', async (t) => {
  const { mount, evaluationApi } = await setup(t)
  const timers = clock(t)
  let complete
  t.mock.method(evaluationApi, 'listDatasets', async () => ({ message: 'success', data: [] }))
  t.mock.method(evaluationApi, 'listRuns', () => new Promise((resolve) => { complete = resolve }))
  const { app, state } = await mount('/src/modules/knowledge/ui/KnowledgeEvaluationWorkspace.vue', { kbId: 'kb' })
  app.unmount()
  complete({ message: 'success', data: [{ run_id: 'late', status: 'running' }] })
  await setImmediate()
  assert.deepEqual(state.runs.value, [])
  assert.equal(timers.size, 0)
})

test('评估轮询等待当前请求完成，终态停止观察', async (t) => {
  const { mount, evaluationApi } = await setup(t)
  const timers = clock(t)
  const pending = []
  t.mock.method(evaluationApi, 'listDatasets', async () => ({ message: 'success', data: [] }))
  t.mock.method(evaluationApi, 'listRuns', () => new Promise((resolve) => pending.push(resolve)))
  const { state } = await mount('/src/modules/knowledge/ui/KnowledgeEvaluationWorkspace.vue', { kbId: 'kb' })
  pending.shift()({ message: 'success', data: [{ run_id: 'run', status: 'running' }] })
  await setImmediate()
  const [id, callback] = [...timers][0]
  timers.delete(id)
  callback()
  assert.equal(pending.length, 1, '同一轮未完成时不发起第二次读取')
  assert.equal(timers.size, 0)
  pending.shift()({ message: 'success', data: [{ run_id: 'run', status: 'completed' }] })
  await setImmediate()
  assert.equal(state.runs.value[0].status, 'completed')
  assert.equal(timers.size, 0)
})

test('评估单个读取失败时，仍等另一读取结束才安排下一轮', async (t) => {
  const { mount, evaluationApi } = await setup(t)
  const timers = clock(t)
  let failDatasets = false
  let finishRun
  t.mock.method(evaluationApi, 'listDatasets', async () => {
    if (failDatasets) throw new Error('评估基准暂不可用')
    return { message: 'success', data: [] }
  })
  t.mock.method(evaluationApi, 'listRuns', () => failDatasets
    ? new Promise((resolve) => { finishRun = resolve })
    : Promise.resolve({ message: 'success', data: [{ run_id: 'run', status: 'running' }] })
  )
  const { state } = await mount('/src/modules/knowledge/ui/KnowledgeEvaluationWorkspace.vue', { kbId: 'kb' })
  await setImmediate()
  failDatasets = true
  const [id, callback] = [...timers][0]
  timers.delete(id)
  callback()
  await setImmediate()
  assert.equal(timers.size, 0, '一个接口失败不能在另一接口仍挂起时安排下一轮')
  finishRun({ message: 'success', data: [{ run_id: 'run', status: 'completed' }] })
  await setImmediate()
  assert.equal(state.runs.value[0].status, 'running', '整体读取失败不能发布部分新快照')
  assert.equal(timers.size, 1)
})


test('评估创建完成时旧概览在途，合并刷新仍读取新任务并开始观察', async (t) => {
  const { mount, evaluationApi } = await setup(t)
  const timers = clock(t)
  const pending = []
  t.mock.method(evaluationApi, 'listDatasets', async () => ({ message: 'success', data: [] }))
  t.mock.method(evaluationApi, 'listRuns', () => new Promise((resolve) => pending.push(resolve)))
  const { state } = await mount('/src/modules/knowledge/ui/KnowledgeEvaluationWorkspace.vue', { kbId: 'kb' })
  void state.handleRunCreated()
  void state.handleDatasetCreated()
  assert.equal(pending.length, 1, '操作完成不与旧概览并发读取')
  pending.shift()({ message: 'success', data: [] })
  await setImmediate()
  assert.equal(pending.length, 1, '旧快照无活跃任务时仍合并补读一次')
  pending.shift()({ message: 'success', data: [{ run_id: 'new', status: 'running' }] })
  await setImmediate()
  assert.equal(state.runs.value[0].run_id, 'new')
  assert.equal(timers.size, 1)
})
