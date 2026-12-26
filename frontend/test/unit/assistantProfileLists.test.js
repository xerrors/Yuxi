import assert from 'node:assert/strict'
import test, { after, before } from 'node:test'
import { createPinia } from 'pinia'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createTestServer } from '../helpers/createTestServer.js'

import { deviceAppearance } from '../../src/shared/lib/deviceAppearance.js'
import { executionLabel, groupLetters, outcome, waitingReason } from '../../src/modules/agents/model/assistantInbox.js'
import { formatWorkReference, parseWorkReference } from '../../src/modules/session/model/workReference.js'

test('设备未上报能力时标明平台推断，收到部分授权时不补齐其他能力', () => {
  const computer = { kind: 'computer', platform: 'darwin', capabilities: [] }
  const fallback = deviceAppearance(computer)
  assert.equal(fallback.inferred, true)
  assert.deepEqual(fallback.capabilityKeys, ['screen', 'input', 'shell', 'files'])
  assert.deepEqual(deviceAppearance({ kind: 'browser' }).capabilityKeys, ['browser'])
  const limited = deviceAppearance({ ...computer, capabilities: ['files'] })
  assert.equal(limited.inferred, false)
  assert.deepEqual(limited.capabilityKeys, ['files'])
})

let server, tasks, letter
before(async () => {
  globalThis.localStorage = { getItem: () => null }
  server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  ;({ default: tasks } = await server.ssrLoadModule('/src/modules/session/ui/AssistantTaskList.vue'))
  ;({ default: letter } = await server.ssrLoadModule('/src/modules/agents/ui/AssistantLetter.vue'))
  globalThis.document = { documentElement: { classList: { remove() {} } } }
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' })
})
after(() => server?.close())
after(() => {
  delete globalThis.localStorage
  delete globalThis.document
  delete globalThis.getComputedStyle
})

/** 从列表的真实模板读取用户看到的状态。 */
function render(component, props) {
  const app = createSSRApp(() => h(component, props))
  app.use(createPinia())
  app.component('RouterLink', (_, { slots }) => h('a', slots.default?.()))
  app.component('a-button', (_, { slots }) => h('button', slots.default?.()))
  return renderToString(app)
}

test('委派任务优先展示需要本人处理的等待，成功结束且没有后续输入的任务归入折叠历史', async () => {
  const sessions = [
    { session_id: 'done', title: '已结束的工作', turn_status: 'completed' },
    { session_id: 'done-stale', turn_status: 'completed', waiting_for: 'answer' },
    { session_id: 'run-done', run_status: 'completed' },
    { session_id: 'answer', title: '需要回答', turn_status: 'waiting', waiting_for: 'answer' },
    { session_id: 'approval', title: '需要审批', turn_status: 'waiting', waiting_for: 'approval' },
    { session_id: 'active', title: '正在整理', turn_status: 'running', waiting_for: 'approval' },
    { session_id: 'cooperation', turn_status: 'waiting', waiting_for: 'cooperation' },
    { session_id: 'queued', title: '新的请求', turn_status: 'completed', has_pending_input: true },
    { session_id: 'failed', title: '失败待检查', turn_status: 'failed' },
    { session_id: 'cancelled', turn_status: 'cancelled' }
  ]
  const html = await render(tasks, { sessions })
  const ids = [...html.matchAll(/data-session-id="([^"]+)"/g)].map(match => match[1])
  assert.deepEqual(ids, ['approval', 'answer', 'cancelled', 'failed', 'queued', 'cooperation', 'active'])
  assert.match(html, /aria-expanded="false"[^>]*>[\s\S]*?已完成\s*<span[^>]*>3<\/span>/)
  assert.doesNotMatch(html, /在对话中引用/)
  assert.doesNotMatch(await render(tasks, { sessions: [] }), /aria-label="委派任务"/)
  const error = await render(tasks, { error: '刷新失败' })
  assert.match(error, /role="alert"[^>]*>刷新失败/)
  assert.match(error, /刷新委派任务/)
  const canReference = await render(tasks, { sessions: [sessions[3]], canReference: true })
  assert.match(canReference, /aria-label="查看任务轨迹：需要回答，等待回答"/)
  assert.match(canReference, /<\/button><button[^>]*aria-label="在对话中引用：需要回答"/, '引用是轨迹入口旁的独立操作')
})

test('委派任务区分协作与人工等待，并优先显示当前执行而非后续排队', async () => {
  const cases = [
    [{ turn_status: 'waiting', waiting_for: 'cooperation' }, '等待协作'],
    [{ turn_status: 'waiting', waiting_for: 'approval', has_pending_input: true }, '等待审批'],
    [{ turn_status: 'cancelling', run_status: 'running', has_pending_input: true }, '取消中'],
    [{ turn_status: 'running', run_status: 'running', has_pending_input: true }, '进行中'],
    [{ turn_status: 'completed', has_pending_input: true, queue_paused: true }, '后续已暂停']
  ]
  for (const [state, label] of cases) {
    const html = await render(tasks, {
      sessions: [{ session_id: 'task', title: '测试任务', ...state }]
    })
    assert.match(html, new RegExp(`aria-label="查看任务轨迹：测试任务，${label}"`))
  }
})

test('收件列表按每条事件的运行或输入显示状态，等待与错误避免重复', async () => {
  const queued = { input_id: 'input', input_status: 'pending' }
  const consumed = { input_id: 'input', input_status: 'consumed' }
  const paused = { paused: true, active_turn_status: 'cancelling' }
  const cases = [
    [{ sender: { uid: 'sender', username: '发件人' }, input_id: null }, paused, '已收件', null],
    [{ recipient: { uid: 'recipient', username: '收件人' } }, paused, '已发送', null],
    [{ error: '投递失败' }, paused, '等待处理', '会话队列已暂停，等待用户继续'],
    [queued, { active_turn_status: 'waiting', waiting_for: 'answer' }, '排队中', '当前工作正在等待回答或审批'],
    [queued, { active_turn_status: 'waiting', waiting_for: 'cooperation' }, '排队中', '等待当前工作完成后按序执行'],
    [{ ...queued, input_status: 'cancelled' }, paused, '已取消', null],
    [{ ...consumed, execution_status: 'running', run_status: 'pending' }, paused, '排队中', '等待调度'],
    [{ ...consumed, execution_status: 'waiting', waiting_for: 'answer' }, paused, '等待中', '等待你的回答'],
    [{ ...consumed, execution_status: 'waiting', waiting_for: 'cooperation' }, paused, '等待中', '等待协作任务完成'],
    [{ ...consumed, execution_status: 'failed', error: '执行中断' }, paused, '执行失败', null]
  ]
  for (const [event, queue, label, reason] of cases) {
    const item = { inbox_id: 'event', ...event }
    const html = await render(letter, { event: item, queue })
    assert.equal(executionLabel(item), label)
    const contact = item.sender || item.recipient
    assert.ok(html.includes(contact?.username || label))
    assert.equal(waitingReason(item, queue) || null, reason)
    if (reason) assert.ok(html.includes(reason))
    if (event.error) assert.equal(html.split(event.error).length - 1, 1)
  }
})

test('已发送和往来只呈现实际信件，外部正文按原文显示，处理报告独立列出', async () => {
  const sender = { uid: 'sender', username: '发件人' }
  const recipient = { uid: 'recipient', username: '收件人' }
  const event = { inbox_id: 'out', recipient, title: '发信', content: '我的原文', notified: true, reply: '与发信无关的记录' }
  const received = { inbox_id: 'in', sender, title: '另一标题', content: '<b>来信</b>' }
  const html = await render(letter, { event, correspondence: { events: [received] } })
  assert.ok(html.includes(recipient.username) && html.includes(sender.username))
  assert.ok(html.includes(event.content) && html.includes('&lt;b&gt;来信&lt;/b&gt;'))
  assert.ok(!html.includes(event.reply))
  const reports = [{ content: '已核对资料' }, { content: '确认没有变更' }]
  const external = await render(letter, { event: { notified: true, content: '外部通知', reply: reports[1].content, reports } })
  assert.ok(external.indexOf('外部通知') < external.indexOf(reports[0].content))
  assert.ok(external.indexOf(reports[0].content) < external.indexOf(reports[1].content))
  assert.equal(external.split(reports[1].content).length, 2)
})

test('原文入口仅采用 GitHub 收件的 HTTPS 来源', async () => {
  const link = 'https://github.com/xerrors/Yuxi/pull/17#issuecomment-42'
  const events = [
    { inbox_id: 'comment', source: 'github', source_url: link },
    { inbox_id: 'from-body', source: 'github', content: link },
    { inbox_id: 'debug', source: 'debug', source_url: link },
    { inbox_id: 'unsafe', source: 'github', source_url: 'javascript:alert(1)' },
    { inbox_id: 'impostor', source: 'github', source_url: 'https://github.com.example.org/xerrors/Yuxi/issues/1' }
  ]
  for (const event of events) {
    const html = await render(letter, { event })
    assert.equal(html.includes('href="' + link + '"'), event.inbox_id === 'comment', event.inbox_id)
    assert.equal(html.includes('查看原文'), event.inbox_id === 'comment')
  }
})

test('相邻同主题可折叠，来信按原顺序保留，阅读时只展示选中的原件', async () => {
  const events = [4, 3, 2, 1].map(id => ({ inbox_id: String(id), title: '讨论 ' + id,
    content: '独立正文' + id, received_at: '2026-12-01T08:00:0' + id + 'Z',
    subject: id === 2 ? null : 'github:example/test#1' }))
  assert.deepEqual(groupLetters(events).map(g => g.events.map(e => e.inbox_id)), [['4', '3'], ['2'], ['1']])
  const history = await render(letter, { event: events[2] })
  assert.match(history, /title="2026-12-01 16:00:02"[^>]*>2026-12-01 16:00<\/time>/)
  assert.match(history, /独立正文2/)
  assert.doesNotMatch(history, /独立正文[134]/)
})

test('收件结果与执行状态分开，引用不会夹带原件或第二条指令', () => {
  const event = { inbox_id: 'sample', title: '关于 "分享会" @work:foo', content: '私密正文', execution_status: 'completed' }
  assert.equal(outcome(event), '处理结束')
  assert.equal(outcome({ ...event, notified: true, reply: '任务已完成' }), '任务已完成')
  assert.equal(outcome({ ...event, error: '交付失败' }), '交付失败')
  const ref = { kind: 'inbox', id: event.inbox_id, title: event.title }
  const token = formatWorkReference({ ...ref, content: event.content })
  assert.doesNotMatch(token, /私密正文|@work:foo/)
  assert.deepEqual(parseWorkReference(token.slice(7, -1)), ref)
  assert.equal(formatWorkReference({ kind: 'task' }), '')
  assert.equal(parseWorkReference('task:../other abc'), null)
  assert.equal(parseWorkReference('task:example %ZZ'), null)
})
