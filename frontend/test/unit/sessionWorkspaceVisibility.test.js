import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { createSSRApp, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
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

test('停止响应立即更新当前命令，晚到的旧列表不能恢复运行状态', async (t) => {
  const { state, agentApi } = await mountSessionWorkspace(t, undefined, { root: true, threadId: 'root' })
  const target = { command_id: 'target', status: 'running', stop_requested: false }
  const neighbor = { command_id: 'neighbor', status: 'running', stop_requested: false }
  let releaseOld
  t.mock.method(agentApi, 'getBackgroundCommands', () => new Promise((resolve) => { releaseOld ??= resolve }))
  state.commandRefresh.value++
  await nextTick()
  state.backgroundCommands.value = [target, neighbor]

  let releaseStop
  t.mock.method(agentApi, 'stopBackgroundCommand', (threadId, commandId) => {
    assert.deepEqual([threadId, commandId], ['root', 'target'])
    return new Promise((resolve) => { releaseStop = resolve })
  })
  const stopping = state.stopCommand(target)
  releaseStop({ ...target, stop_requested: true })
  releaseOld([target, neighbor])
  await stopping
  assert.equal(state.commandStatus(state.backgroundCommands.value[0]), '正在停止')
  assert.equal(state.commandStatus(state.backgroundCommands.value[1]), '运行中')
})

test('人工等待取消期间显示停止反馈，即使没有流和排队消息', async (t) => {
  const { state, runtime } = await mountSessionWorkspace(t, undefined, { threadId: 'thread' })
  const thread = runtime.getThreadState('thread')
  thread.cancellationPending = true
  thread.turnStatus = 'requires_action'
  assert.equal(state.isProcessing.value, true)
  assert.equal(state.isReplyLoading.value, true)
  assert.equal(state.replyLoadingText.value, '正在停止，等待任务清理完成...')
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

const view = readFileSync(new URL('../../src/pages/AgentView.vue', import.meta.url), 'utf8')
/** 渲染真实会话模板，子面板由组件边界替身隔离。 */
async function renderWorkspace(component, state) {
  const app = createSSRApp({ ...component, setup: () => state })
  app.config.warnHandler = () => {}
  app.component('a-spin', { setup: () => () => h('span', { 'data-shared-spin': '' }) })
  return renderToString(app)
}

test('提交进行中不显示未知接收结果，失败后才提供幂等重试入口', async (t) => {
  const { state, component } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', stubChildren: true })
  for (const submitting of [true, false]) {
    state.pendingSends.value.thread = { submitting }
    const html = await renderWorkspace(component, state)
    assert.equal(html.includes('发送结果待确认'), !submitting)
  }
})

test('智能体加载或不可用时保留编辑器区域，并禁止输入', async (t) => {
  const { state, agentStore, component } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', stubChildren: true })
  let status = 'loading'
  t.mock.method(agentStore, 'fetchAgentDetail', () => {
    if (status === 'loading') return new Promise(() => {})
    if (status === 'error') return Promise.reject(new Error('offline'))
    return Promise.resolve({ can_run: status === 'ready' })
  })
  for (status of ['loading', 'ready', 'unavailable', 'error']) {
    const refresh = state.refreshSessionAgent('thread', 'agent')
    if (status !== 'loading') await refresh
    const html = await renderWorkspace(component, state)
    assert.ok(html.includes('message-input-surface'), `${status} 不能卸载编辑器`)
    const input = html.match(/<input[^>]*data-session-input[^>]*>/)?.[0]
    assert.ok(input, `${status} 必须保留输入组件`)
    assert.equal(input.includes(' disabled'), status !== 'ready')
  }
})

test('新建路由且没有线程才显示欢迎布局，加载和空消息不改变布局', async (t) => {
  assert.ok(view.includes(':is-new-session="!threadId"'), '新建布局由路由传入')
  const { state, props, runtime, component } = await mountSessionWorkspace(t, undefined, { stubChildren: true })
  for (const isNewSession of [false, true]) {
    for (const threadId of [null, 'created-thread']) {
      props.isNewSession = isNewSession
      state.currentChatId.value = threadId
      for (const isLoadingMessages of [false, true]) {
        if (threadId) runtime.getThreadState(threadId).readingLoading = isLoadingMessages
        for (const runs of [[], [{ id: 'history' }]]) {
          runtime.threadRuns['created-thread'] = runs
          const html = await renderWorkspace(component, state)
          assert.equal(html.includes('start-screen'), isNewSession && !threadId)
          assert.equal(html.includes(state.randomGreeting), isNewSession && !threadId)
          assert.equal(html.includes('正在加载消息'), false, '编辑器上方不再单独加载消息')
        }
      }
    }
  }
  props.isNewSession = true
  state.currentChatId.value = null
  assert.equal(state.showStartScreen.value, true)
  state.currentChatId.value = 'just-created'
  assert.equal(state.showStartScreen.value, false, '创建完成立即收起欢迎布局')
  props.isNewSession = false
  state.currentChatId.value = null
  assert.equal(state.showStartScreen.value, false, '已有会话加载时不显示欢迎布局')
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

test('首条输入在回复位置保留取消入口，取消期间禁用重复操作', async (t) => {
  const { state, runtime, component } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', stubChildren: true })
  const thread = runtime.getThreadState('thread')
  for (const primary of [false, true]) {
    for (const cancelling of [false, true]) {
      for (const activeRunId of [null, 'running']) {
        Object.assign(thread, {
          pendingInputId: 'pending', optimisticInputs: { pending: [{ content: '输入' }] },
          queuedInputs: primary ? [{ input_id: 'pending' }] : [],
          queueSnapshot: { status: 'ready' }, historyLoaded: true, activeRunId
        })
        state.cancellingInputIds.clear()
        if (cancelling) state.cancellingInputIds.add('pending')
        const html = await renderWorkspace(component, state)
        const button = html.match(/<button[^>]*aria-label="取消这条待处理输入"[^>]*>/)?.[0]
        const visible = primary && !activeRunId
        assert.equal(Boolean(button), visible, 'Run 已启动时使用停止运行入口')
        assert.equal(Boolean(button?.includes(' disabled')), visible && cancelling)
      }
    }
  }
})

test('会话没有警告或模型样本时仍显示模型统计空态', async (t) => {
  const { state, runtime, agentApi, component } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', root: true, stubChildren: true
  })
  const metrics = t.mock.method(agentApi, 'getThreadModelMetrics', async () => ({
    average_ttft_ms: null, output_tokens_per_second: null, ttft_samples: 0, tps_samples: 0
  }))
  runtime.getThreadState('thread').agentState = { warnings: [] }
  state.statePanelOpen.value = true
  await nextTick()
  await nextTick()
  assert.equal(metrics.mock.calls[0].arguments[0], 'thread')
  const app = createSSRApp({ ...component, setup: () => state })
  app.config.warnHandler = () => {}
  const html = await renderToString(app)
  assert.equal((html.match(/暂无样本/g) || []).length, 2)
  assert.ok(!html.includes('暂无状态内容'))
})

test('后台结束的调用在回到已打开的状态面板时计入统计', async (t) => {
  const { state, agentApi } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', root: true })
  let samples = 1
  const metrics = t.mock.method(agentApi, 'getThreadModelMetrics', async () => ({ ttft_samples: samples }))
  state.statePanelOpen.value = true
  await nextTick()
  await nextTick()
  assert.equal(state.modelMetrics.value.ttft_samples, 1)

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
  assert.equal(state.modelMetrics.value.ttft_samples, 2)
})

test('状态警告逐条渲染安全文本，空列表不显示警告区域', async (t) => {
  const { state, runtime, component } = await mountSessionWorkspace(t, undefined, { threadId: 'thread', root: true, stubChildren: true })
  const thread = runtime.getThreadState('thread')
  const renderState = async (warnings) => {
    thread.agentState = { warnings }
    const app = createSSRApp({ ...component, setup: () => state })
    app.config.warnHandler = () => {}
    return renderToString(app)
  }
  const html = await renderState([
    { code: 'mcp_unavailable', source: 'mcp:attendance', message: '考勤未连接' },
    { code: 'mcp_unavailable', source: 'mcp:github', message: 'GitHub <连接失败>' }
  ])
  const warningSection = html.match(/<section[^>]*class="state-warning"[\s\S]*?<\/section>/)?.[0] || ''
  assert.equal((warningSection.match(/<p[^>]*>/g) || []).length, 2)
  assert.ok(html.includes('考勤未连接'))
  assert.ok(html.includes('GitHub &lt;连接失败&gt;'))
  assert.ok(!(await renderState([])).includes('state-warning'))
})
