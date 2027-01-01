import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createSSRApp, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import { mountSessionWorkspace } from '../helpers/sessionWorkspace.js'
import { createThreadDraftStore, DRAFT_THREAD_ID } from '../../src/modules/session/model/thread_draft.js'

test('已有凭据先打开输入框，身份确认后只恢复本人草稿', async (t) => {
  const values = new Map()
  const storage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key)
  }
  const { state } = await mountSessionWorkspace(t, undefined, { stubChildren: true, storage })
  createThreadDraftStore(2, storage).write(DRAFT_THREAD_ID, '本人的草稿')
  state.userStore.applySession({ access_token: 'restored', role: 'user' })
  assert.equal(state.userInput.value, '')
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ id: 2, username: 'reader', uid: 'reader', role: 'user' })
  )
  await state.userStore.restoreSession()
  assert.equal(state.userInput.value, '本人的草稿')
  state.userInput.value = '继续编辑'
  assert.equal(createThreadDraftStore(2, storage).read(DRAFT_THREAD_ID), '继续编辑')
})

test('登录后的首页问题只在新会话激活时追加一次，保留已有草稿', async (t) => {
  const { state, props } = await mountSessionWorkspace(t, undefined, {
    stubChildren: true, props: { active: false }
  })
  state.userInput.value = '原有草稿'
  state.chatUI.saveEntryDraft('首页问题')
  props.active = true
  await nextTick()
  assert.equal(state.userInput.value, '原有草稿\n\n首页问题')
  props.active = false
  await nextTick()
  props.active = true
  await nextTick()
  assert.equal(state.userInput.value, '原有草稿\n\n首页问题')
})

test('空闲标签页切换会话不覆盖另一页新写的草稿，切回时能读到新内容', async (t) => {
  const data = new Map()
  const storage = {
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, value),
    removeItem: key => data.delete(key)
  }
  const other = createThreadDraftStore('test-user', storage)
  other.write('saved', '旧草稿')
  const { state } = await mountSessionWorkspace(t, undefined, {
    stubChildren: true, storage, props: { agentId: 'agent' }
  })
  other.write(DRAFT_THREAD_ID, '另一页的新会话')
  state.currentChatId.value = 'saved'
  await nextTick()
  assert.equal(other.read(DRAFT_THREAD_ID), '另一页的新会话')
  assert.equal(state.userInput.value, '旧草稿')
  other.write('saved', '另一页的更新')
  state.currentChatId.value = null
  await nextTick()
  assert.equal(other.read('saved'), '另一页的更新')
  assert.equal(state.userInput.value, '另一页的新会话')
})

test('同一浏览器换账号后，输入框和附件只属于当前账号，重新登录可找回本人的会话草稿', async (t) => {
  const data = new Map([['yuxi:thread-input-draft:__draft__', '旧版无主草稿']])
  const storage = {
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, value),
    removeItem: key => data.delete(key)
  }
  const { state } = await mountSessionWorkspace(t, undefined, {
    stubChildren: true, storage, props: { agentId: 'agent' }
  })
  const login = user_id => state.userStore.applySession({ user_id, access_token: user_id, role: 'user' })
  const select = async id => {
    state.currentChatId.value = id
    await nextTick()
    return state.userInput.value
  }
  assert.equal(state.userInput.value, '')
  state.userInput.value = '甲的新会话'
  await state.handleAttachmentUpload()
  state.handleTmpAttachmentsAdded([{ id: 'first-file' }])
  assert.equal(await select('saved'), '')
  state.userInput.value = '甲的已有会话'
  assert.equal(await select(null), '甲的新会话')
  assert.equal(state.currentPendingThreadAttachments.value[0].id, 'first-file')

  state.userStore.logout()
  assert.equal(state.userInput.value, '')
  assert.equal(state.attachmentUploadModalOpen.value, false)
  login('second')
  assert.equal(state.userInput.value, '')
  assert.deepEqual(state.currentPendingThreadAttachments.value, [])
  state.userInput.value = '乙的新会话'
  assert.equal(await select('saved'), '')
  state.userInput.value = '乙的已有会话'
  login('test-user')
  assert.equal(state.userInput.value, '甲的已有会话')
  assert.equal(await select(null), '甲的新会话')
  assert.deepEqual(state.currentPendingThreadAttachments.value, [])
  login('second')
  assert.equal(state.userInput.value, '乙的新会话')
})

test('更换账号后不查询旧附件，也不显示旧附件的解析通知', async (t) => {
  const { state } = await mountSessionWorkspace(t)
  const upload = Promise.withResolvers()
  t.mock.method(state.threadApi, 'uploadDraftFile', () => upload.promise)
  const lookup = t.mock.method(state.threadApi, 'getDraftFile', async () => ({ parse_methods: [] }))
  let panel
  await renderToString(createSSRApp({
    setup() {
      panel = state.AttachmentTmpUploadModal.setup({ open: true }, { expose() {}, emit() {} })
      return () => null
    }
  }))
  const parsed = Promise.withResolvers()
  const notice = t.mock.method(message, 'success', () => {})
  const parse = t.mock.method(state.threadApi, 'parseDraftFile', () => parsed.promise)
  const parsing = panel.handleParse({ file: { id: 'previous-draft' }, selectedParseMethod: 'rapid_ocr' })
  const pending = panel.uploadFile(new File(['text'], 'first.txt'))
  assert.equal(parse.mock.callCount(), 1)
  state.userStore.applySession({ user_id: 2, access_token: 'second', role: 'user' })
  upload.resolve({ id: 'first-draft', filename: 'first.txt', bytes: 4 })
  parsed.resolve({ id: 'previous-draft', status: 'parsed' })
  await Promise.all([pending, parsing])
  assert.equal(lookup.mock.callCount(), 0)
  assert.equal(notice.mock.callCount(), 0)
})

/** 装配普通会话的可执行状态，草稿与持久运行仍使用真实工作区逻辑。 */
async function readyWorkspace(t, options = {}) {
  const mounted = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', stubChildren: true,
    ...options, props: { agentId: 'agent', isNewSession: false, ...options.props }
  })
  t.mock.method(mounted.agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  await mounted.state.refreshSessionAgent('thread', 'agent')
  return { ...mounted, thread: mounted.runtime.getThreadState('thread') }
}

test('换账号后，迟到的新建会话结果不能发送旧草稿或把旧文字还给新账号', async (t) => {
  const send = t.mock.fn(async () => true)
  const { state, agentStore } = await mountSessionWorkspace(t, undefined, {
    props: { agentId: 'agent' }, stubChildren: true, send
  })
  t.mock.method(agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  const started = Promise.withResolvers()
  const pending = Promise.withResolvers()
  t.mock.method(state.chatThreadsStore, 'createThread', () => {
    started.resolve()
    return pending.promise
  })
  agentStore.agents = [{ agent_id: 'agent', can_run: true }]
  state.userInput.value = '甲的内容'
  const sending = state.handleSendMessage()
  await started.promise
  state.userStore.applySession({ user_id: 'second', access_token: 'second', role: 'user' })
  state.userInput.value = '乙的内容'
  pending.resolve({ id: 'old', agent: { id: 'agent' }, yuxi: {} })
  await sending
  assert.equal(send.mock.callCount(), 0)
  assert.equal(state.currentChatId.value, null)
  assert.equal(state.userInput.value, '乙的内容')
})

test('等待压缩回执时换账号，不能用新账号刷新上一个会话的状态', async (t) => {
  const { state, runtime, agentApi } = await readyWorkspace(t)
  const pending = Promise.withResolvers()
  const compress = t.mock.method(agentApi, 'compressThreadContext', () => pending.promise)
  const read = t.mock.method(agentApi, 'getAgentState', async () => ({ agent_state: {} }))
  const notice = t.mock.method(message, 'success', () => {})
  const action = state.handleContextCompression()
  assert.equal(compress.mock.callCount(), 1)
  state.userStore.applySession({ user_id: 'second', access_token: 'second', role: 'user' })
  t.after(runtime.observeThread('thread', {}))
  pending.resolve({ status: 'completed' })
  await action
  assert.equal(read.mock.callCount(), 0)
  assert.equal(notice.mock.callCount(), 0)
})

test('换账号后不向新用户显示上一次停止操作的回执', async (t) => {
  const pending = Promise.withResolvers()
  const stop = t.mock.fn(() => pending.promise)
  const { state, thread } = await readyWorkspace(t, { runtime: { requestTurnCancellation: stop } })
  const notice = t.mock.method(message, 'info', () => {})
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', currentTurnId: 'turn' })
  const stopping = state.handleSendOrStop({})
  assert.equal(stop.mock.callCount(), 1)
  state.userStore.logout()
  state.userStore.applySession({ user_id: 'second', access_token: 'second', role: 'user' })
  pending.resolve(true)
  await stopping
  assert.equal(notice.mock.callCount(), 0)
})

test('重新登录后取消同一条排队输入，旧回执不能刷新新队列或解开新请求的按钮', async (t) => {
  const previous = Promise.withResolvers()
  const current = Promise.withResolvers()
  const refresh = t.mock.fn(async () => {})
  const cancel = t.mock.fn(() => current.promise)
  cancel.mock.mockImplementationOnce(() => previous.promise)
  const { state } = await readyWorkspace(t, { runtime: { cancelInput: cancel, resumeQueuedInputs: refresh } })
  const notice = t.mock.method(message, 'success', () => {})
  const first = state.handleCancelQueuedInput('input')
  state.userStore.applySession({ user_id: 'test-user', access_token: 'test-token', role: 'user' })
  const second = state.handleCancelQueuedInput('input')
  previous.resolve(true)
  await first
  assert.equal(cancel.mock.callCount(), 2)
  assert.equal(state.cancellingInputIds.has('input'), true)
  assert.equal(refresh.mock.callCount(), 0)
  assert.equal(notice.mock.callCount(), 0)
  current.resolve(true)
  await second
  assert.equal(state.cancellingInputIds.has('input'), false)
  assert.equal(refresh.mock.callCount(), 1)
  assert.equal(notice.mock.callCount(), 1)
})

test('普通会话仅有图片时可以发送，运行中图片草稿替换停止入口，移除后恢复停止', async (t) => {
  const sent = []
  const { state, thread } = await readyWorkspace(t, {
    send: async (id, draft) => { sent.push({ id, draft }); return true }
  })
  state.agentInputAreaRef.value = { hasImages: true }
  assert.equal(state.isSendButtonDisabled.value, false, '纯图片也是可发送草稿')
  assert.equal(state.shouldShowStopButton.value, false)
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', activeRunSteerable: true })
  assert.equal(state.shouldShowStopButton.value, false, '有图片时按钮继续表示发送')
  assert.equal(state.canSubmitAlternative.value, true)
  state.agentInputAreaRef.value.hasImages = false
  assert.equal(state.shouldShowStopButton.value, true, '移除最后一张图片恢复停止')
  assert.equal(state.canSubmitAlternative.value, false)
  const image = { mimeType: 'image/png', base64: 'aW1hZ2U=' }
  await state.handleSendOrStop({ images: [image] })
  assert.equal(sent[0].id, 'thread')
  assert.deepEqual(sent[0].draft.images, [image])
  assert.equal(sent[0].draft.mode, 'follow_up', '普通图片消息保留 FIFO 语义')
})

test('普通引导和发送按钮共同遵守忙碌条件，解除阻塞后才提交 steer', async (t) => {
  const { state, thread, props } = await readyWorkspace(t)
  const submissions = []
  state.agentInputAreaRef.value = { submit: mode => submissions.push(mode) }
  state.userInput.value = '调整执行方向'
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', activeRunSteerable: true })
  const blockedCases = [
    ['发送被调用者禁用', () => { props.sendDisabled = true }, () => { props.sendDisabled = false }],
    ['读取历史中', () => { state.getThreadState(state.currentChatId.value).readingLoading = true }, () => { state.getThreadState(state.currentChatId.value).readingLoading = false }],
    ['提交待确认', () => { state.pendingSends.value.thread = { submitting: true } }, () => { delete state.pendingSends.value.thread }],
    ['取消清理中', () => { thread.cancellationPending = true }, () => { thread.cancellationPending = false }],
    ['等待人工操作', () => { thread.turnStatus = 'requires_action' }, () => { thread.turnStatus = 'running' }],
    ['缺少运行归属', () => { thread.activeRunId = null }, () => { thread.activeRunId = 'run' }],
    ['当前运行不可引导', () => { thread.activeRunSteerable = false }, () => { thread.activeRunSteerable = true }],
    ['发送冷却中', () => { state.sendCooldownActive.value = true }, () => { state.sendCooldownActive.value = false }]
  ]
  for (const [label, block, restore] of blockedCases) {
    block()
    assert.equal(state.canSubmitAlternative.value, false, label)
    state.handleAlternativeSend()
    assert.deepEqual(submissions, [], label + '不能提交引导')
    restore()
  }
  assert.equal(state.canSubmitAlternative.value, true)
  state.handleAlternativeSend()
  assert.deepEqual(submissions, ['steer'])
})

test('等待协作时默认发送到当前任务，排队按钮显式提交 follow-up', async (t) => {
  const sent = []
  const { state, thread } = await readyWorkspace(t, {
    send: async (_, draft) => { sent.push(draft.mode); return true }
  })
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', cooperationWaiting: true })
  let queued
  state.agentInputAreaRef.value = { submit: (mode) => { queued = state.handleSendOrStop({ mode }) } }

  state.userInput.value = '留给下一轮'
  assert.equal(state.canSubmitAlternative.value, true)
  state.handleAlternativeSend()
  await queued
  state.sendCooldownActive.value = false
  state.userInput.value = '补充当前任务'
  await state.handleSendOrStop({})

  assert.deepEqual(sent, ['follow_up', 'steer'])
})

test('等待协作期间允许把已有排队请求转为引导，人工等待和取消仍拒绝', async (t) => {
  const { state, thread } = await readyWorkspace(t)
  const input = { input_id: 'queued', status: 'pending', kind: 'follow_up' }
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', cooperationWaiting: true })
  assert.equal(state.canPromoteQueuedInput(input), true)
  assert.equal(state.canPromoteQueuedInput({ ...input, attachment_status: 'preparing' }), false)
  thread.cancellationPending = true
  assert.equal(state.canPromoteQueuedInput(input), false)
  thread.cancellationPending = false
  Object.assign(thread, { cooperationWaiting: false, turnStatus: 'requires_action' })
  assert.equal(state.canPromoteQueuedInput(input), false)
})

test('调用者禁用发送时，普通 follow-up 和 steer 都不能绕过提交边界', async (t) => {
  const sent = []
  const { state, thread } = await readyWorkspace(t, {
    props: { sendDisabled: true }, send: async (id, draft) => { sent.push({ id, draft }); return true }
  })
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', activeRunSteerable: true })
  state.userInput.value = '准备中的草稿'
  state.agentInputAreaRef.value = { hasImages: true }
  assert.equal(state.isSendButtonDisabled.value, true)
  for (const mode of ['follow_up', 'steer']) {
    assert.equal(await state.handleSendMessage({ mode, images: [{ imageUrl: 'data:image/png;base64,aW1hZ2U=' }] }), false)
  }
  assert.deepEqual(sent, [])
  assert.equal(state.userInput.value, '准备中的草稿')
})

test('审批模式保存完成前暂停发送，首条新输入使用已保存的模式', async (t) => {
  const sent = []
  const { state, thread } = await readyWorkspace(t, {
    send: async (id, draft) => { sent.push({ id, draft }); return true }
  })
  thread.detail.yuxi.tool_approval_mode = 'always_trust'
  state.userInput.value = '需要审批的请求'
  const { promise, resolve } = Promise.withResolvers()
  const update = t.mock.method(state.chatThreadsStore, 'updateThread', () => promise)

  const saving = state.handleToolApprovalModeSelect('default')
  assert.equal(state.isSendButtonDisabled.value, true)
  assert.equal(state.widgetActionsDisabled.value, true)
  assert.equal(await state.handleSendMessage(), false)
  assert.equal(await state.handleSendMessage({ text: '组件输入', fromWidget: true }), false)
  assert.deepEqual(sent, [])
  Object.assign(thread, { isStreaming: true, activeRunId: 'run', currentTurnId: 'turn' })
  state.userInput.value = ''
  assert.equal(state.shouldShowStopButton.value, true)
  assert.equal(state.isSendButtonDisabled.value, false, '保存审批模式期间仍可停止当前运行')
  thread.isStreaming = false
  state.userInput.value = '需要审批的请求'

  resolve({ ...thread.detail, yuxi: { ...thread.detail.yuxi, tool_approval_mode: 'default' } })
  await saving
  assert.equal(update.mock.calls[0].arguments[3], 'default')
  assert.equal(state.isSendButtonDisabled.value, false)
  assert.equal(await state.handleSendMessage(), true)
  assert.equal(sent[0].draft.toolApprovalMode, 'default')
})

test('普通会话在目录为空时采用已授权详情的名称、模型与配置', async (t) => {
  const { state, agentStore } = await readyWorkspace(t)
  agentStore.agents = []
  agentStore.agentDetails.agent = {
    agent_id: 'agent', name: '已授权智能体', can_run: true,
    config_json: { context: { model: 'provider:detail', system_prompt: '详情配置' } },
    configurable_items: {}
  }
  assert.equal(state.currentAgentName.value, '已授权智能体')
  assert.equal(state.currentModelSpec.value, 'provider:detail')
  assert.equal(state.agentConfig.value.system_prompt, '详情配置')
})

/** 延迟导航读取，使用真实路由观察 member_session_id 协议。 */
async function routeWorkspace(t) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/agent/:thread_id', name: 'AgentCompWithThreadId', component: { render: () => null } },
    { path: '/other', component: { render: () => null } }
  ] })
  await router.push('/agent/thread?member_session_id=first')
  const mounted = await mountSessionWorkspace(t, undefined, { router, root: true, threadId: 'thread' })
  const pending = new Map()
  t.mock.method(mounted.agentApi, 'getSessionNavigation', id => new Promise((resolve, reject) => pending.set(id, { resolve, reject })))
  return { ...mounted, router, pending }
}

const member = id => ({ session_id: id, name: id, tree_root_session_id: 'thread', parent_session_id: 'thread' })

test('保留相同地址重新登录，旧协作树和迟到的成员定位不能进入新工作区', async (t) => {
  const loaded = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (!url.endsWith('/cooperation')) return Response.json({})
    loaded.resolve()
    return Response.json({ sessions: [member('first')] })
  })
  const { state, pending } = await routeWorkspace(t)
  await loaded.promise
  await setImmediate()
  assert.equal(state.cooperationSessions.value[0]?.session_id, 'first')
  const opening = state.openSessionFromRoute('first')
  state.userStore.applySession({ access_token: 'test-token', user_id: 'test-user', role: 'user' })
  pending.get('first').resolve(member('first'))
  await opening
  assert.deepEqual(state.cooperationSessions.value, [])
  assert.equal(state.isFilePanelOpen.value, false)
})

test('普通 member 路由恢复只打开最新目标，旧错误不覆盖侧栏且不重写路由', async (t) => {
  const { state, router, pending } = await routeWorkspace(t)
  const route = router.currentRoute.value
  const old = state.openSessionFromRoute('first')
  const latest = state.openSessionFromRoute('latest')
  pending.get('latest').resolve(member('latest'))
  await latest
  pending.get('first').reject(new Error('过期读取失败'))
  await old
  assert.equal(state.agentPanelActiveSectionKey.value, 'session:latest')
  assert.equal(state.isFilePanelOpen.value, true)
  assert.equal(router.currentRoute.value, route, '恢复沿用当前 member_session_id 路由')
})

test('关闭侧栏、清除成员路由或离页后，迟到恢复不能重开成员', async (t) => {
  const { state, router, pending } = await routeWorkspace(t)
  for (const action of ['close', 'clear', 'leave']) {
    const request = state.openSessionFromRoute(action)
    if (action === 'close') state.closeFilePanel()
    if (action === 'clear') await state.openSessionFromRoute(null)
    if (action === 'leave') await router.push('/other')
    pending.get(action).resolve(member(action))
    await request
    assert.equal(state.isFilePanelOpen.value, false, action)
    assert.equal(state.agentPanelSections.value.some(section => section.sessionId === action), false, action)
  }
})

test('普通路由恢复拒绝外根或根本身，当前读取错误交回路由协调器', async (t) => {
  const { state, pending } = await routeWorkspace(t)
  for (const invalid of [
    { ...member('external'), tree_root_session_id: 'other' },
    { ...member('thread'), parent_session_id: null }
  ]) {
    const request = state.openSessionFromRoute(invalid.session_id)
    pending.get(invalid.session_id).resolve(invalid)
    await assert.rejects(request, /会话不属于当前主页面/)
    assert.equal(state.isFilePanelOpen.value, false)
  }
  const request = state.openSessionFromRoute('unavailable')
  pending.get('unavailable').reject(new Error('当前读取失败'))
  await assert.rejects(request, /当前读取失败/)
})
