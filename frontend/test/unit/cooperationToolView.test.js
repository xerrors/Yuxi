import assert from 'node:assert/strict'
import test from 'node:test'
import { collectCooperationContext, getCooperationToolTargets, groupCooperationEntries, withCurrentSessionNames } from '../../src/modules/session/model/cooperationToolView.js'

const sessions = [
  { session_id: 'child-1', name: 'tester', path: '/root/tester' },
  { session_id: 'child-2', name: 'tester', path: '/root/other/tester' }
]
test('协作入口用精确回执匹配多个等待目标，相同名称保持不同会话', () => {
  const messages = [{ tool_calls: [
    { name: 'create_session', tool_call_result: { content: JSON.stringify({ session_id: 'child-1', input_id: 'input-1' }) } },
    { name: 'submit_input', tool_call_result: { content: { session_id: 'child-2', input_id: 'input-2' } } }
  ] }]
  const { tasks } = collectCooperationContext(messages, sessions)
  assert.deepEqual(getCooperationToolTargets({ name: 'wait_inputs', args: { input_ids: ['input-1', 'input-2'] } }, { sessions, tasks }), [
    { sessionId: 'child-1', name: 'tester' }, { sessionId: 'child-2', name: 'tester' }
  ])
})

test('工具回执与历史列表共享 thread_id，重名只按 ID 导航', () => {
  const context = { sessions: [
    { thread_id: 'a', title: '同名' }, { thread_id: 'b', title: '同名' }
  ], tasks: new Map() }
  const entry = { sessionId: 'b', name: '同名' }
  assert.deepEqual(getCooperationToolTargets({ name: 'send_message', args: { thread_id: 'b' } }, context), [entry])
  assert.deepEqual(getCooperationToolTargets({ name: 'wait', result: { results: [{ thread_id: 'b' }] } }, context), [entry])
  assert.deepEqual(getCooperationToolTargets({ name: 'create_session', args: { title: '同名' } }, context),
    [{ sessionId: undefined, name: '同名' }])
})

test('未知任务不猜测会话，相同名称也不作为导航身份', () => {
  const context = { sessions, tasks: new Map() }
  assert.deepEqual(getCooperationToolTargets({ name: 'send_message', args: { thread_id: 42 } }, context), [{ sessionId: undefined, name: '' }])
  assert.deepEqual(getCooperationToolTargets({ name: 'wait_inputs', args: { input_ids: ['missing'] } }, context), [{ sessionId: undefined, name: '' }])
  assert.deepEqual(getCooperationToolTargets({ name: 'submit_input', args: { target: 'tester' } }, context), [{ sessionId: undefined, name: '' }])
})

test('wait 从任务结果或已解析的会话 ID 导航', () => {
  const context = { sessions, tasks: new Map() }
  assert.deepEqual(getCooperationToolTargets({ name: 'wait', args: {} }, context), [])
  assert.deepEqual(getCooperationToolTargets({ name: 'wait', args: {}, result: { results: [
    { input_id: 'first', session_id: 'child-1', terminal: true },
    { input_id: 'second', session_id: 'child-2', terminal: false }
  ] } }, context), [{ sessionId: 'child-1', name: 'tester' }, { sessionId: 'child-2', name: 'tester' }])
  assert.deepEqual(getCooperationToolTargets({ name: 'wait', args: { target: '/old/path' }, result: {
    reason: 'nothing_to_wait_for', session_id: 'child-1', results: []
  } }, context), [{ sessionId: 'child-1', name: 'tester' }])
})

test('默认与指定会话的等待按各自范围展示', () => {
  const entries = [{}, { target: '/root/tester' }].map((args, index) => ({
    type: 'tool', key: String(index), toolCall: { name: 'wait', args, status: 'waiting' }
  }))
  assert.deepEqual(groupCooperationEntries(entries).map((group) => group.toolCalls.length), [1, 1])
})

test('连续同类协作合并，推理、错误和不同动作保持原顺序与全部调用', () => {
  const entry = (id, name = 'create_session', status = 'success') => ({ type: 'tool', key: id, toolCall: { id, name, status } })
  const entries = [entry('a'), entry('b'), entry('c'), { type: 'reasoning', key: 'r', content: 'thinking' },
    entry('d'), entry('e', 'wait_inputs'), entry('f', 'wait_inputs', 'error'), entry('g', 'wait_inputs', 'error')]
  const groups = groupCooperationEntries(entries)
  assert.deepEqual(groups.map((item) => item.key), ['a', 'r', 'd', 'e', 'f', 'g'])
  assert.deepEqual(groups[0].toolCalls.map((call) => call.id), ['a', 'b', 'c'])
  assert.equal(groups[1], entries[3])
  assert.equal(groups[4].status, 'error')
  assert.equal(groups[5].status, 'error')
})

test('独立根会话的等待结果通过创建回执显示各自的标题', () => {
  const results = [{ thread_id: 'a', title: '资料' }, { thread_id: 'b', title: '校对' }]
  const context = collectCooperationContext([{ tool_calls: results.map(result => ({ name: 'create_session', result })) }], [])
  const call = { name: 'wait', result: { results: [{ thread_id: 'b' }, { thread_id: 'a' }] } }
  assert.deepEqual(getCooperationToolTargets(call, context).map(item => item.name), ['校对', '资料'])
})

test('旧路径只展示文字，目录中有相同路径也不能跳转，明确 ID 保留导航', () => {
  const context = collectCooperationContext([{ tool_calls: [
    { name: 'list_sessions', result: { sessions } }
  ] }], [])
  const targets = getCooperationToolTargets({ name: 'wait_sessions', args: { targets: ['/root/tester', 'child-2'] } }, context)
  assert.deepEqual(targets, [{ sessionId: undefined, name: '/root/tester' }, { sessionId: 'child-2', name: 'tester' }])
})

test('旧版正常返回和超时的等待记录分组展示', () => {
  const entries = [false, false, true, true].map((waitTimedOut, index) => ({
    type: 'tool', key: `${index}`, toolCall: { name: 'wait_inputs', status: 'success',
      tool_call_result: { content: { results: [], wait_timed_out: waitTimedOut } } }
  }))
  const groups = groupCooperationEntries(entries)
  assert.deepEqual(groups.map(group => group.toolCalls.length), [2, 2])
  assert.deepEqual(groups.map(group => group.waitReason), ['', 'timeout'])
})

test('助理与任务改名按目录身份刷新双向链接，保留旧消息和精确来源', () => {
  const { memberNames } = collectCooperationContext([
    { tool_calls: [{ name: 'list_sessions', result: { sessions: [{ session_id: 'other', title: '旧回执' }] } }] }
  ], [{ session_id: 'main', name: '新名', title: '旧标题' }, { session_id: 'task', title: '当前任务' }])
  const target = { session_id: 'main', name: '旧名', run_id: 'run' }
  const message = { input_origin: { kind: 'session', label: '旧名', target } }
  const current = withCurrentSessionNames(message, memberNames)
  assert.equal(current.input_origin.label, '新名')
  assert.deepEqual(current.input_origin.target, { ...target, name: '新名' })
  assert.equal(message.input_origin.label, '旧名')
  const card = { type: 'created-session', session: { id: 'task', name: '原题' } }
  assert.equal(withCurrentSessionNames(card, memberNames).session.name, '当前任务')
  const other = { type: 'created-session', session: { id: 'other', name: '原题' } }
  assert.equal(withCurrentSessionNames(other, memberNames), other)
})
