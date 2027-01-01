import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createSSRApp, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { mountSessionWorkspace } from '../helpers/sessionWorkspace.js'

test('根会话进入新等待点后刷新状态面板的检查点数据', async (t) => {
  let observedState = { token_usage: { total_tokens: 10 } }
  const { state, runtime } = await mountSessionWorkspace(t, undefined, { root: true, threadId: 'root' })
  const thread = runtime.getThreadState('root')
  t.mock.method(runtime, 'fetchAgentState', async () => { thread.agentState = observedState })
  Object.assign(thread, { readingReady: true, isStreaming: true, turnStatus: 'in_progress' })
  await nextTick()
  assert.equal(state.currentAgentState.value.token_usage.total_tokens, 10)

  observedState = { token_usage: { total_tokens: 35 } }
  Object.assign(thread, {
    isStreaming: false, turnStatus: 'requires_action', pendingInterrupt: { waitpointId: 'wait-1' }
  })
  await nextTick()
  assert.equal(state.currentAgentState.value.token_usage.total_tokens, 35)

  observedState = { token_usage: { total_tokens: 42 } }
  thread.runStateVersion++
  await nextTick()
  assert.equal(state.currentAgentState.value.token_usage.total_tokens, 42, '同一等待点对账使旧读取失效后仍会刷新')
})

test('人工等待取消期间显示停止反馈，即使没有流和排队消息', async (t) => {
  const { state, runtime } = await mountSessionWorkspace(t, undefined, { threadId: 'thread' })
  const thread = runtime.getThreadState('thread')
  thread.cancellationPending = true
  thread.turnStatus = 'requires_action'
  assert.equal(state.isProcessing.value, true)
  assert.equal(state.isReplyLoading.value, true)
})

test('隐藏成员标签继续接收终态但不标已读；显示后恢复可见副作用', async (t) => {
  const { state, props } = await mountSessionWorkspace(t, undefined, {
    threadId: 'child', props: { active: false }
  })
  const viewed = []
  t.mock.method(state.chatThreadsStore, 'markThreadViewed', (id) => { viewed.push(id) })
  const complete = (threadId = 'child') => state.handleTerminal({ threadId, runId: 'run' })
  complete()
  assert.deepEqual(viewed, [])
  props.active = true
  complete()
  assert.deepEqual(viewed, ['child'])
  props.pageVisible = false
  complete()
  assert.deepEqual(viewed, ['child'])
  props.pageVisible = true
  complete('other-thread')
  assert.deepEqual(viewed, ['child'])
})

test('另一视图完成审批后，本视图立即解除旧等待点的输入遮罩', async (t) => {
  const { state, runtime } = await mountSessionWorkspace(t, undefined, { threadId: 'thread' })
  const shared = runtime.getThreadState('thread')
  const pending = { threadId: 'thread', kind: 'question', interruptedRunId: 'run', waitpointId: 'approval-1', questions: [{ question_id: 'q', question: '问题' }] }
  Object.assign(shared, { currentTurnId: 'turn', activeRunId: 'run', turnStatus: 'requires_action', pendingInterrupt: pending })
  assert.equal(state.currentApprovalModalVisible.value, true)
  shared.pendingInterrupt = null
  assert.equal(state.currentApprovalModalVisible.value, false)
  shared.pendingInterrupt = { ...pending, interruptedRunId: 'run2', waitpointId: 'approval-2' }
  assert.equal(state.currentApprovalModalVisible.value, false)
  shared.activeRunId = 'run2'
  assert.equal(state.currentApprovalModalVisible.value, true)
})

test('智能体不可用时拒绝发送，恢复后可以提交', async (t) => {
  const sent = []
  const { state, agentStore } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', stubChildren: true,
    send: async (id, draft) => { sent.push([id, draft.text]); return true }
  })
  let canRun = false
  t.mock.method(agentStore, 'fetchAgentDetail', async () => ({ can_run: canRun }))
  await state.refreshSessionAgent('thread', 'agent')
  await state.handleSendMessage({ text: 'draft' })
  assert.deepEqual(sent, [])
  canRun = true
  await state.refreshSessionAgent('thread', 'agent')
  await state.handleSendMessage({ text: 'draft' })
  assert.deepEqual(sent, [['thread', 'draft']])
})

test('同一登录会话变更部门或角色后重新核对发送权限，旧详情不能覆盖新结果', async (t) => {
  const sent = []
  const { server, state, agentStore, agentApi } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', stubChildren: true,
    send: async (id, draft) => { sent.push([id, draft.text]); return true }
  })
  const agent = { agent_id: 'agent', can_run: true }
  const prior = Promise.withResolvers()
  const canRun = () => state.userStore.departmentId !== 2 || state.userStore.userRole === 'admin'
  agentStore.isInitialized = false
  t.mock.method(agentStore, 'initialize', async () => {
    agentStore.agents = canRun() ? [agent] : []
  })
  const detail = t.mock.method(agentApi, 'getAgentDetail', async () => ({ agent: { ...agent, can_run: canRun() } }))
  await state.refreshSessionAgent('thread', 'agent')
  assert.equal(state.sessionAgentStatus.value, 'ready')
  state.userInput.value = '保留草稿'
  await refreshProfile(server, state.userStore, { department_id: 2 })
  assert.equal(state.sessionAgentStatus.value, 'loading')
  await setImmediate()
  assert.equal(state.sessionAgentStatus.value, 'unavailable')
  await state.handleSendMessage()
  assert.deepEqual(sent, [])
  assert.equal(state.userInput.value, '保留草稿')

  detail.mock.mockImplementationOnce(() => prior.promise)
  const pending = state.refreshSessionAgent('thread', 'agent')
  await refreshProfile(server, state.userStore, { role: 'admin' })
  await setImmediate()
  assert.equal(state.sessionAgentStatus.value, 'ready')
  prior.resolve({ agent: { ...agent, can_run: false } })
  await pending
  await state.handleSendMessage()
  assert.deepEqual(sent, [['thread', '保留草稿']])
})

test('隐藏会话换部门后不发起详情请求，重新打开不等旧请求结束', async (t) => {
  const { server, state, agentStore, agentApi, props } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', stubChildren: true
  })
  agentStore.isInitialized = false
  t.mock.method(state.chatThreadsStore, 'markThreadViewed', async () => {})
  const old = Promise.withResolvers()
  const detail = t.mock.method(agentApi, 'getAgentDetail', async () => ({ agent_id: 'agent', can_run: true }))
  detail.mock.mockImplementationOnce(() => old.promise)
  const load = () => state.initializeThreadInput({ threadId: 'thread' })
  const pending = load()
  props.active = false
  await refreshProfile(server, state.userStore, { department_id: 2 })
  await nextTick()
  await load()
  assert.equal(detail.mock.callCount(), 1)
  props.active = true
  await nextTick()
  await load()
  assert.equal(detail.mock.callCount(), 2)
  assert.equal(state.sessionAgentStatus.value, 'ready')
  old.resolve({ agent_id: 'agent', can_run: false })
  await pending
  assert.equal(state.sessionAgentStatus.value, 'ready')
})

test('首条待消费输入只展示消息气泡，后续输入、暂停及附件准备保留队列入口', async (t) => {
  const { state, runtime } = await mountSessionWorkspace(t, undefined, { threadId: 'thread' })
  const thread = runtime.getThreadState('thread')
  Object.assign(thread, {
    pendingInputId: 'primary', optimisticInputs: { primary: [{ content: '首条消息' }] },
    queuedInputs: [{ input_id: 'primary' }, { input_id: 'later' }], queueSnapshot: { status: 'ready' }
  })
  assert.equal(state.primaryQueuedInput.value.input_id, 'primary')
  assert.deepEqual(state.visibleQueuedInputs.value.map(input => input.input_id), ['later'])
  assert.equal(state.currentQueuedInputs.value.length, 2, '展示去重不能改写持久队列投影')
  thread.queueSnapshot.status = 'paused'
  assert.equal(state.primaryQueuedInput.value, null)
  assert.equal(state.visibleQueuedInputs.value.length, 2, '暂停后必须保留继续队列及取消入口')
  thread.queueSnapshot.status = 'ready'
  thread.queuedInputs[0].attachment_status = 'preparing'
  assert.equal(state.primaryQueuedInput.value, null)
  assert.equal(state.visibleQueuedInputs.value.length, 2, '附件准备状态仍需展示')
  delete thread.queuedInputs[0].attachment_status
  delete thread.optimisticInputs.primary
  assert.equal(state.primaryQueuedInput.value, null)
  assert.equal(state.visibleQueuedInputs.value.length, 2, '没有消息气泡时不能隐藏排队输入')
})

test('取消同一个排队输入时只投递一次请求', async (t) => {
  const cancelled = []
  const { state } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', stubChildren: true,
    runtime: { cancelInput: async (...args) => { cancelled.push(args); return false } }
  })
  await Promise.all([state.handleCancelQueuedInput('pending'), state.handleCancelQueuedInput('pending')])
  assert.deepEqual(cancelled, [['thread', 'pending']])
  assert.equal(state.cancellingInputIds.has('pending'), false)
})

test('会话没有警告或模型样本时仍读取按模型分组的统计', async (t) => {
  const { state, runtime, agentApi } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', root: true, stubChildren: true
  })
  const emptyMetrics = {
    models: {},
    summary: {
      average_ttft_ms: null,
      ttft_samples: 0,
      output_tokens_per_second: null,
      tps_samples: 0
    }
  }
  const metrics = t.mock.method(agentApi, 'getThreadModelMetrics', async () => emptyMetrics)
  runtime.getThreadState('thread').agentState = { warnings: [] }
  state.statePanelOpen.value = true
  await nextTick()
  await nextTick()
  assert.equal(metrics.mock.calls[0].arguments[0], 'thread')
  assert.deepEqual(state.modelMetrics.value, emptyMetrics)
  assert.equal(state.modelMetricsError.value, false)
})

test('后台结束的调用在回到已打开的状态面板时计入统计', async (t) => {
  const { state, agentApi } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', root: true })
  let samples = 1
  const metrics = t.mock.method(agentApi, 'getThreadModelMetrics', async () => ({
    models: { 'fixture/model': { ttft_samples: samples } }
  }))
  state.statePanelOpen.value = true
  await nextTick()
  await nextTick()
  assert.equal(state.modelMetrics.value.models['fixture/model'].ttft_samples, 1)

  document.visibilityState = 'hidden'
  state.handlePageVisibilityChange()
  await nextTick()
  samples = 2
  state.handleTerminal('thread')
  await nextTick()
  assert.equal(metrics.mock.callCount(), 1)

  document.visibilityState = 'visible'
  state.handlePageVisibilityChange()
  await nextTick()
  await nextTick()
  assert.equal(state.modelMetrics.value.models['fixture/model'].ttft_samples, 2)
})

test('状态警告中的 HTML 作为纯文本输出', async (t) => {
  const { state, runtime, component } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', root: true, stubChildren: true })
  runtime.getThreadState('thread').agentState = {
    warnings: [{ code: 'mcp_unavailable', source: 'mcp:fixture', message: '<b>fixture</b>' }]
  }
  const app = createSSRApp({ ...component, setup: () => state })
  app.config.warnHandler = () => {}
  const html = await renderToString(app)
  assert.ok(html.includes('&lt;b&gt;fixture&lt;/b&gt;'))
  assert.ok(!html.includes('<b>fixture</b>'))
})
