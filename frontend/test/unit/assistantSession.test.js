import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { mountSessionWorkspace } from '../helpers/sessionWorkspace.js'
import { assistantDeliveryLabel } from '../../src/modules/session/model/assistantMessages.js'
import { buildMessageDebugEntries } from '../../src/modules/session/model/messageDebug.js'

const wakeupSource = { source: 'assistant_wakeup', channel: 'internal', external_id: 'wakeup-1' }
const inboxSource = { source: 'assistant_inbox', channel: 'debug', external_id: 'inbox-1' }

/** 读取工作区当前模式对应的消息分组。 */
async function getGroups(workspace) {
  const { useThreadMessageProjection } = await workspace.server.ssrLoadModule(
    '/src/modules/session/model/threadMessageProjection.js'
  )
  return useThreadMessageProjection(workspace.state.currentChatId, () => workspace.state.effectiveAssistantMode.value).runGroups
}


test('助理旧消息只标记飞书收发和失败，多段消息只标记首段', () => {
  const label = (delivery, index = 0) => assistantDeliveryLabel({ delivery, source_index: index })
  for (const source of ['web', 'api', 'background']) {
    assert.equal(label({ source }), '')
    assert.equal(label({ source, target: 'web', status: 'sent' }), '')
  }
  assert.ok(label({ source: 'feishu' }))
  assert.ok(label({ source: 'feishu', target: 'web', status: 'sent' }))
  const external = { source: 'web', target: 'feishu', status: 'queued' }
  assert.ok(label(external))
  assert.notEqual(label(external), label({ ...external, status: 'sent' }))
  assert.equal(label(external, 1), '')
  assert.ok(label({ source: 'web', target: 'web', status: 'failed' }))
})

test('Assistant 摘要轮询发现空闲期间已完成的主会话运行，交付可见且主会话不进入委派卡片', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true, realLoading: true,
    props: { isNewSession: false, assistantMode: true } })
  let latest = 'before'
  const summary = () => ({ session_id: 'assistant', turn_id: latest, current_run_id: latest,
    result_run_id: latest, turn_status: 'completed', run_status: 'completed' })
  t.mock.method(h.agentApi, 'getAssistantSessions', async ({ activeOnly }) => ({
    sessions: activeOnly ? [] : [{ session_id: 'delegated', turn_status: 'completed' }]
  }))
  t.mock.method(h.agentApi, 'getCooperationSummary', async () => ({ sessions: [summary()] }))
  t.mock.method(h.assistantSessionApi, 'getPublicThread', async () => ({ id: 'assistant', agent: { id: 'agent' },
    yuxi: { current_turn: { id: latest, status: 'completed' } } }))
  t.mock.method(h.assistantSessionApi, 'getThreadTurn', async () => ({ id: latest, status: 'completed',
    yuxi: { current_run_id: latest, output: [], runs: [] } }))
  t.mock.method(h.assistantSessionApi, 'getThreadQueue', async () => ({ inputs: [], status: 'ready' }))
  t.mock.method(h.agentApi, 'getAgentState', async () => ({ agent_state: {} }))
  t.mock.method(h.agentApi, 'getSessionItems', async () => ({ has_more: false, last_id: null,
    yuxi: { runs: [{ id: latest, turn_id: latest, status: 'completed' }] },
    data: [{ id: 'leak', type: 'message', role: 'assistant', status: 'completed', turn_id: latest,
      content: [{ type: 'output_text', text: '不应出现的内部轨迹' }],
      yuxi: { run_id: latest, message_id: 9 } }] }))
  t.mock.method(h.agentApi, 'getAssistantConversation', async () => ({ object: 'list', has_more: false,
    first_id: latest === 'before' ? null : '3', last_id: latest === 'before' ? null : '3',
    yuxi: { runs: [{ id: latest, turn_id: latest, status: 'completed', timing: { created_at: '2026-11-06T00:00:00Z' } }] },
    data: latest === 'before' ? [] : [{
      id: '3:send:delivery', type: 'message', role: 'assistant', source_message_id: 3, source_index: 0,
      turn_id: latest, run_id: latest, created_at: '2026-11-06T00:00:00Z',
      content: [{ type: 'output_text', text: '后台主动交付' }]
    }] }))
  t.after(h.runtime.observeThread('assistant', {}))
  assert.equal(await h.runtime.loadThread('assistant', { assistant: true }), true)
  for (let i = 0; i < 8; i++) await setImmediate()
  assert.equal(h.runtime.getThreadState('assistant').isStreaming, false)
  latest = 'background-completed'
  await h.state.refreshCooperation()
  for (let i = 0; i < 8; i++) await setImmediate()
  const shown = (await getGroups(h)).value.flatMap(group => group.messages).map(message => message.content)
  assert.deepEqual(shown, ['后台主动交付'])
  assert.deepEqual(h.state.assistantTaskSessions.value, [], '空闲页不加载已完成委派历史')
  h.state.showStartPanel()
  h.state.closeFilePanel()
  h.state.slots['assistant-panel'] = () => null
  h.state.toggleAgentPanel()
  assert.equal(h.state.assistantPanelOpen.value, false)
  assert.equal(h.state.agentPanelActiveSectionKey.value, 'start')
  h.state.openStartSection(h.state.startPanelSections.value.find(tab => tab.key === 'activity'))
  assert.equal(h.state.assistantPanelOpen.value, true)
  for (let i = 0; i < 8; i++) await setImmediate()
  assert.deepEqual(h.state.assistantTaskSessions.value.map(session => session.session_id), ['delegated'])
  h.state.closeFilePanel()
  for (let i = 0; i < 8; i++) await setImmediate()
  assert.deepEqual(h.state.assistantTaskSessions.value, [])
})

test('助理合并直属委派树后展示后代人工待办，资料卡只列直属根', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true,
    props: { isNewSession: false, assistantMode: true } })
  const delegated = [
    { session_id: 'root', name: '资料整理', parent_session_id: null, tree_root_session_id: 'root', turn_status: 'waiting', waiting_for: 'cooperation' },
    { session_id: 'child', name: '子任务问题', parent_session_id: 'root', tree_root_session_id: 'root', turn_status: 'waiting', waiting_for: 'answer' },
    { session_id: 'grandchild', name: '孙任务审批', parent_session_id: 'child', tree_root_session_id: 'root', turn_status: 'waiting', waiting_for: 'approval' },
    { session_id: 'finished', name: '终态残留等待点', parent_session_id: 'root', tree_root_session_id: 'root', turn_status: 'completed', waiting_for: 'approval' }
  ]
  t.mock.method(h.agentApi, 'getAssistantSessions', async () => ({ sessions: delegated }))
  t.mock.method(h.agentApi, 'getCooperationSummary', async () => ({ sessions: [
    { session_id: 'assistant', parent_session_id: null, turn_status: 'completed' }
  ] }))
  t.mock.method(h.agentApi, 'getThreadQueue', async () => ({ inputs: [], status: 'ready' }))
  t.mock.method(h.agentApi, 'getAgentState', async () => ({ agent_state: {} }))
  t.mock.method(h.agentApi, 'getSessionItems', async () => ({ data: [], has_more: false, yuxi: { runs: [] } }))
  t.mock.method(h.agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  for (let i = 0; i < 8; i++) await setImmediate()
  await h.state.refreshCooperation()

  assert.deepEqual(h.state.assistantTaskSessions.value.map(session => session.session_id), ['root'])
  const pending = () => h.state.cooperationPendingActions.value.map(action => action.sessionId)
  assert.deepEqual(pending(), ['child', 'grandchild'])

  delegated[0].turn_status = 'completed'
  await h.state.refreshCooperation()
  assert.deepEqual(pending(), ['child', 'grandchild'], '根任务已完成，后代仍需处理')
  await h.state.openCooperationAttention('grandchild')
  assert.equal(h.state.agentPanelActiveSectionKey.value, 'session:grandchild')
  assert.equal(h.state.visibleAgentPanelSections.value.at(-1).attentionLabel, '待审批')
})

test('调试标签仅采信服务端来源，忽略用户元数据', () => {
  for (const [origin, source, label] of [
    [{ kind: 'wakeup' }, wakeupSource, '内部唤醒'],
    [{ kind: 'inbox' }, inboxSource, '收件事件']
  ]) {
    const user = { id: 'user', type: 'human', content: '系统输入原文',
      metadata: { input_origin: origin, input_source: source }, source: source.source,
      extra_metadata: { input_origin: origin, input_source: source } }
    assert.equal(buildMessageDebugEntries([user])[0].roleLabel, 'User')
    assert.equal(buildMessageDebugEntries([{ ...user, input_origin: origin }])[0].roleLabel, label)
  }
})

test('助理的待发送队列与本地消息按 Input 合并，队列移除后消息仍可见', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true,
    props: { isNewSession: false, assistantMode: true } })
  const state = h.runtime.getThreadState('assistant')
  const local = { id: 'input', type: 'human', content: '用户消息', delivery_status: 'queued',
    extra_metadata: { input_id: 'input' } }
  state.optimisticInputs.input = [local]
  state.queuedInputs = [{ input_id: 'input', status: 'pending', content: '用户消息', message: local }]
  const groups = await getGroups(h)
  const shown = () => groups.value.flatMap(group => group.messages).map(item => item.content)
  assert.deepEqual(shown(), ['用户消息'])
  state.queuedInputs = []
  assert.deepEqual(shown(), ['用户消息'])
})

test('Assistant 隐藏已排队的系统输入，保留普通与来源不完整的用户队列', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true,
    props: { isNewSession: false, assistantMode: true } })
  const state = h.runtime.getThreadState('assistant')
  state.queuedInputs = [
    { input_id: 'wakeup', ...wakeupSource, status: 'pending', content: '内部检查' },
    { input_id: 'inbox', ...inboxSource, status: 'pending', content: '事件原文' },
    { input_id: 'trigger', ...inboxSource, channel: 'inbox', status: 'pending', content: '新 PR' },
    { input_id: 'scheduled', source: 'scheduled_agent', channel: 'worker', external_id: 'occurrence', status: 'pending', content: '计划指令' },
    { input_id: 'user', source: 'web', channel: 'web', status: 'pending', content: '用户追加' },
    { input_id: 'cooperation', source: 'cooperation', channel: 'internal', external_id: null, status: 'pending', content: '执行者追加工作' },
    { input_id: 'partial', source: 'assistant_inbox', channel: 'debug', status: 'pending', content: '来源不完整' },
    { input_id: 'other-channel', ...inboxSource, channel: 'web', status: 'pending', content: '其他渠道' }
  ]
  assert.deepEqual(h.state.currentQueuedInputs.value.map(input => input.input_id), ['user', 'partial', 'other-channel'])
  assert.deepEqual((await getGroups(h)).value.flatMap(group => group.messages).map(message => message.content), ['用户追加', '来源不完整', '其他渠道'])
  h.props.readOnly = true
  assert.deepEqual(h.state.currentQueuedInputs.value.map(input => input.input_id),
    ['wakeup', 'inbox', 'trigger', 'scheduled', 'user', 'cooperation', 'partial', 'other-channel'], '完整轨迹仍可读取完整队列事实')
})

test('助理发送固定为 steer，保留图片附件，不暴露停止', async (t) => {
  const sent = []
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'thread', stubChildren: true,
    props: { isNewSession: false, assistantMode: true }, send: async (thread, draft) => { sent.push({ thread, draft }); return true } })
  h.agentStore.agents = [
    { agent_id: 'writer', name: '写作助手', can_run: true },
    { agent_id: 'hidden', name: '不可运行', can_run: false }
  ]
  assert.deepEqual(h.state.mentionConfig.value.agents.map(agent => agent.agent_id), ['writer'])
  t.mock.method(h.agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  await h.state.refreshSessionAgent('thread', 'agent')
  const text = '@agent:writer @session:"other-thread 资料对话" @file:/notes.md 请整理资料'
  h.state.userInput.value = text
  const image = { imageUrl: 'data:image/png;base64,AQ==', mimeType: 'image/png' }
  h.state.draftFilesByThread.value.thread = [{ id: 'file-a', filename: 'notes.txt', bytes: 12 }]
  await h.state.handleSendMessage({ images: [image] })
  assert.equal(sent[0].draft.text, text)
  assert.equal(sent[0].draft.mode, 'steer')
  assert.equal(sent[0].draft.modelSpec, null)
  assert.equal(sent[0].draft.toolApprovalMode, null)
  assert.deepEqual(sent[0].draft.images, [image])
  assert.equal(sent[0].draft.attachments[0].id, 'file-a')
  h.state.sendCooldownActive.value = false
  const state = h.runtime.getThreadState('thread')
  state.activeRunId = 'run'
  state.isStreaming = true
  state.activeRunSteerable = true
  h.state.userInput.value = ''
  assert.equal(h.state.shouldShowStopButton.value, false)
  assert.equal(h.state.isSendButtonDisabled.value, true)
  const cancel = t.mock.method(h.runtime, 'requestTurnCancellation', async () => { throw Error('不得停止助理') })
  await h.state.handleSendOrStop()
  assert.equal(cancel.mock.callCount(), 0)
  h.state.sendCooldownActive.value = false
  h.state.userInput.value = '换个方向'
  await h.state.handleSendMessage()
  assert.equal(sent.at(-1).draft.mode, 'steer')
})

test('Assistant读取不插入普通对话列表', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { stubChildren: true, props: { isNewSession: false, assistantMode: true } })
  h.state.chatThreadsStore.threads = [{ id: 'ordinary' }]
  await h.state.selectThreadFromRoute('assistant')
  assert.deepEqual(h.state.chatThreadsStore.threads.map(thread => thread.id), ['ordinary'])
})

test('同一助理 Agent 的独立会话沿用普通提交协议', async (t) => {
  const sent = []
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'other', stubChildren: true,
    props: { isNewSession: false }, send: async (thread, draft) => { sent.push({ thread, draft }); return true } })
  const agent = { agent_id: 'agent', is_assistant: true, can_run: true }
  h.agentStore.agentDetails.agent = agent
  t.mock.method(h.agentStore, 'fetchAgentDetail', async () => agent)
  await h.state.refreshSessionAgent('other', 'agent')
  h.state.userInput.value = '普通会话的消息'
  await h.state.handleSendMessage()
  assert.equal(sent[0].thread, 'other')
  assert.equal(sent[0].draft.mode, 'follow_up')
})

test('只读轨迹保留完整普通聊天渲染，但不能从输入或 widget 提交消息', async (t) => {
  const sent = []
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'thread', stubChildren: true,
    props: { isNewSession: false, readOnly: true, assistantMode: true }, send: async (...args) => sent.push(args) })
  assert.equal(h.state.effectiveAssistantMode.value, false)
  h.state.userInput.value = '不能发送'
  assert.equal(await h.state.handleSendMessage(), false)
  assert.equal(sent.length, 0)
})

test('助理未进入可引导运行时，发送按钮与提交动作一致拒绝新输入', async (t) => {
  const sent = []
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true,
    props: { isNewSession: false, assistantMode: true }, send: async (...args) => sent.push(args) })
  t.mock.method(h.agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  await h.state.refreshSessionAgent('assistant', 'agent')
  h.state.userInput.value = '保留这条草稿'
  const state = h.runtime.getThreadState('assistant')
  for (const busy of [
    { cooperationWaiting: true },
    { isStreaming: true, activeRunId: 'run', activeRunSteerable: false },
    { queuedInputs: [{ input_id: 'queued', source: 'chat', status: 'pending' }] },
    { cancellationPending: true }
  ]) {
    Object.assign(state, { cooperationWaiting: false, isStreaming: false, activeRunId: null,
      activeRunSteerable: false, queuedInputs: [], cancellationPending: false }, busy)
    assert.equal(h.state.isSendButtonDisabled.value, true, JSON.stringify(busy))
    assert.equal(await h.state.handleSendMessage(), false)
    assert.equal(h.state.userInput.value, '保留这条草稿')
  }
  assert.equal(sent.length, 0)
})

test('助理主轨迹标签使用当前助理名称，委派任务保留自身标题', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true,
    props: { isNewSession: false, assistantMode: true, inlineSessionNavigation: true, assistantName: '铁蛋' } })
  h.state.openCooperationSession('assistant', '齐天大圣')
  h.state.openCooperationSession('task', '整理资料')
  const title = id => h.state.visibleAgentPanelSections.value.find(section => section.sessionId === id)?.title
  assert.equal(title('assistant'), '铁蛋', '已有主轨迹标题应使用已保存的助理名称')
  assert.equal(title('task'), '整理资料')

  h.props.assistantName = '新名字'
  assert.equal(title('assistant'), '新名字', '打开的标签应随已保存的名称更新')
  assert.equal(title('task'), '整理资料')
  h.state.openCooperationSession('assistant', '齐天大圣')
  assert.equal(title('assistant'), '新名字', '重新打开旧记录不能恢复过期名称')
})

test('助理处理入口从单次事件切回完整轨迹，重复打开复用同一个侧栏标签', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true,
    props: { isNewSession: false, assistantMode: true, inlineSessionNavigation: true } })
  t.mock.method(h.agentApi, 'getCooperationSummary', async () => ({ sessions: [] }))
  t.mock.method(h.agentApi, 'getAssistantSessions', async () => ({ sessions: [] }))
  h.router.addRoute({ path: '/agent-manage', component: { render: () => null } })
  await h.router.push('/agent-manage?tab=assistant&session_id=assistant&turn_id=event')
  t.mock.method(h.agentApi, 'getSessionNavigation', async id => ({ session_id: id }))
  await h.state.openSessionFromRoute('assistant')
  assert.equal(h.state.inboxTraceTurnId.value, 'event')

  await h.state.openMainTrace()
  assert.equal(h.state.inboxTraceTurnId.value, '')
  assert.deepEqual(h.router.currentRoute.value.query, { tab: 'assistant', session_id: 'assistant' })
  h.state.hideFilePanel()
  await h.state.openMainTrace()
  assert.equal(h.state.isFilePanelOpen.value, true)
  assert.equal(h.state.activeAgentPanelSection.value.sessionId, 'assistant')
  assert.equal(h.state.agentPanelSections.value.length, 1)
})

test('助理已打开目标的迟到恢复不废弃当前新点击', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true,
    props: { isNewSession: false, assistantMode: true, inlineSessionNavigation: true } })
  h.router.addRoute({ path: '/assistant', name: 'Assistant', component: { render: () => null } })
  await h.router.push('/assistant?session_id=previous')
  h.state.openCooperationSession('previous', '已打开任务')
  let resolve
  t.mock.method(h.agentApi, 'getSessionNavigation', () => new Promise(done => { resolve = done }))
  const navigating = h.state.navigateToSession('next')
  await h.state.openSessionFromRoute('previous')
  resolve({ session_id: 'next', name: '新任务' })
  await navigating
  assert.deepEqual(h.router.currentRoute.value.query, { session_id: 'next' })
  assert.equal(h.state.agentPanelActiveSectionKey.value, 'session:next')
})

test('真实关闭侧栏入口废弃无轨迹 query 时仍在读取的任务导航', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true,
    props: { isNewSession: false, assistantMode: true, inlineSessionNavigation: true } })
  h.router.addRoute({ path: '/assistant', name: 'Assistant', component: { render: () => null } })
  await h.router.push('/assistant')
  h.state.isFilePanelOpen.value = true
  h.state.agentPanelActiveSectionKey.value = 'file:report'
  let resolve
  t.mock.method(h.agentApi, 'getSessionNavigation', () => new Promise(done => { resolve = done }))
  const navigating = h.state.navigateToSession('late-task')
  h.state.closeFilePanel()
  resolve({ session_id: 'late-task' })
  await navigating
  assert.equal(h.state.isFilePanelOpen.value, false)
  assert.deepEqual(h.router.currentRoute.value.query, {})
})

test('普通入口自动识别助理展示时，导航仍遵守普通页面协议', async (t) => {
  const h = await mountSessionWorkspace(t, undefined, { threadId: 'assistant', stubChildren: true, root: true,
    props: { isNewSession: false, agentId: 'agent' } })
  h.runtime.getThreadState('assistant').detail.yuxi.title = '创建时的名称'
  t.mock.method(h.agentApi, 'getCooperationSummary', async () => ({
    sessions: [{ session_id: 'assistant', name: '当前名称', title: '创建时的名称' }]
  }))
  t.mock.method(h.agentApi, 'getAssistantSessions', async () => ({ sessions: [] }))
  h.state.mainThread.value = { threadId: 'assistant', assistantMode: true }
  assert.equal(h.state.effectiveAssistantMode.value, true)
  await setImmediate()
  assert.equal(h.state.currentSessionTitle.value, '当前名称')
  h.router.addRoute({ path: '/agent/:thread_id', name: 'AgentCompWithThreadId', component: { render: () => null } })
  await h.router.push('/agent/assistant')
  const child = { session_id: 'child', tree_root_session_id: 'assistant', parent_session_id: 'assistant', name: '子任务' }
  t.mock.method(h.agentApi, 'getSessionNavigation', async id => id === 'child' ? child :
    { session_id: id, tree_root_session_id: 'other', parent_session_id: 'other' })
  await h.state.navigateToSession(child)
  assert.equal(h.router.currentRoute.value.path, '/agent/assistant')
  assert.deepEqual(h.router.currentRoute.value.query, { member_session_id: 'child' })
  await h.state.openSessionFromRoute('child')
  assert.equal(h.state.agentPanelActiveSectionKey.value, 'session:child')
  await assert.rejects(h.state.openSessionFromRoute('foreign'), /会话不属于当前主页面/)
  await h.state.navigateToSession({ session_id: 'task', tree_root_session_id: 'task', parent_session_id: null })
  assert.equal(h.router.currentRoute.value.path, '/agent/task')
  assert.deepEqual(h.router.currentRoute.value.query, {})
})
