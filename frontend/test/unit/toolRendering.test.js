import assert from 'node:assert/strict'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { after, before, test } from 'node:test'
import { createTestServer } from '../helpers/createTestServer.js'
import { createSSRApp, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

let server
let ToolCallRenderer
let useAgentStore

before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} }
  globalThis.document = {
    documentElement: { classList: { add() {}, remove() {} } },
    getElementsByTagName: () => []
  }
  globalThis.window = { addEventListener() {}, removeEventListener() {} }
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' })
  server = await createTestServer({
    root: path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..'),
    server: { middlewareMode: true }
  })
  ;({ useAgentStore } = await server.ssrLoadModule('/src/modules/agents/index.js'))
  ;({ default: ToolCallRenderer } = await server.ssrLoadModule(
    '/src/modules/session/ui/tools/ToolCallRenderer.vue'
  ))
})

after(async () => {
  await server?.close()
  delete globalThis.localStorage
  delete globalThis.document
  delete globalThis.window
  delete globalThis.getComputedStyle
})

/** 通过实际工具入口核对数据归属、转义和敏感字段。 */
const render = (toolCall, { configureStore, items, ...props } = {}) => {
  const pinia = createPinia()
  configureStore?.(useAgentStore(pinia))
  const app = createSSRApp({ render: () => h(ToolCallRenderer, { toolCall, ...props }) })
    .use(pinia)
    .use(createRouter({ history: createMemoryHistory(), routes: [] }))
  if (items) app.provide('sessionAgentConfigurableItems', ref(items))
  return renderToString(app)
}

test('加载插件只使用当前会话的目录，缺少条目时不借用另一智能体的名称', async () => {
  for (const options of [[{ key: 'abridge', name: 'session-plugin' }], []]) {
    const html = await render({ name: 'load_plugin', args: { plugin_id: 'abridge' } }, {
      items: { plugins: { options } },
      configureStore(store) {
        store.selectedAgentId = 'agent-a'
        store.agents = [{ agent_id: 'agent-a', configurable_items: {
          plugins: { options: [{ key: 'abridge', name: 'other-agent-plugin' }] }
        } }]
      }
    })
    assert.ok(html.includes(options.length ? 'session-plugin' : 'abridge'))
    assert.doesNotMatch(html, /other-agent-plugin/)
  }
})

test('协作等待只返回每轮首个终态结果，正文经过转义', async () => {
  const html = await render({
    name: 'wait',
    args: {},
    result: {
      reason: 'session_message',
      results: [
        { session_id: 'a', turn_id: 'one', terminal: true, status: 'completed', output: '<script>example()</script>' },
        { session_id: 'a', turn_id: 'one', input_id: 'another', terminal: true, status: 'completed', output: 'duplicate-output' },
        { session_id: 'b', turn_id: 'two', terminal: true, status: 'failed', error: { message: 'worker unavailable' } },
        { session_id: 'a', turn_id: 'three', terminal: false, status: 'running', output: 'pending-output' }
      ]
    }
  }, { cooperationView: { sessions: [{ session_id: 'a' }, { session_id: 'b' }], tasks: new Map(), openSession() {} } })
  assert.match(html, /&lt;script&gt;example\(\)&lt;\/script&gt;/)
  assert.match(html, /worker unavailable/)
  assert.doesNotMatch(html, /<script\b|pending-output|duplicate-output/i)
})

test('折叠的浏览器操作保留目标，不泄露填写内容', async () => {
  const action = { type: 'fill', element_ref: 'ref-42', text: 'private-input' }
  const html = await render({ name: 'browser_act', args: { action }, result: { status: 'executed', result: {} } })
  assert.match(html, /ref-42/)
  assert.doesNotMatch(html, /private-input/)
})

test('设备连接以实际授权的能力为准，不混入申请范围和设备的其他能力', async () => {
  const html = await render({
    name: 'session_open',
    args: { capabilities: ['requested-only'] },
    result: {
      status: 'active', capabilities: ['granted-only'],
      device: { id: 'fixture', name: 'workstation', capabilities: ['device-only'] }
    }
  })
  assert.match(html, /granted-only/)
  assert.doesNotMatch(html, /requested-only|device-only/)
})

test('设备文件按纯文本输出，正文不能执行脚本或生成本地链接', async () => {
  const result = { status: 'executed', result: { path: '/tmp/example.txt', content: '<script>example()</script>' } }
  const html = await render({ name: 'file_read', result }, { defaultExpanded: true })
  assert.match(html, /&lt;script&gt;example\(\)&lt;\/script&gt;/)
  assert.doesNotMatch(html, /<script\b|href="\/tmp/i)
})

test('无效图片的编码和危险地址不能出现在工具结果中', async () => {
  const result = [
    { type: 'text', text: 'safe-result' },
    { type: 'image', base64: 'private-payload' },
    { type: 'image_url', image_url: { url: 'javascript:alert(1)' } }
  ]
  const html = await render({ name: 'unknown_tool', result }, { defaultExpanded: true })
  assert.match(html, /safe-result/)
  assert.doesNotMatch(html, /private-payload|javascript:/)
})

test('网页正文和表格单元格中的 HTML 都只能作为文本显示', async () => {
  const renderRead = (result) => {
    const receipt = { status: 'executed', result }
    return render({ name: 'browser_read', result: [{ type: 'text', text: JSON.stringify(receipt) }] }, { defaultExpanded: true })
  }
  const text = await renderRead({ mode: 'text', text: '<script>remote()</script>', offset: 0, total: 25 })
  assert.match(text, /&lt;script&gt;remote\(\)&lt;\/script&gt;/)
  assert.doesNotMatch(text, /<script\b/i)
  const rows = [{ table: 0, cells: [{ text: '<img onerror=remote()>' }] }]
  const table = await renderRead({ mode: 'tables', rows, offset: 0, total: 1 })
  assert.match(table, /&lt;img onerror=remote\(\)&gt;/)
  assert.doesNotMatch(table, /<img\b/i)
})

test('技能安装的部分失败优先于成功回执，技能名称不触发误判', async () => {
  const { default: InstallSkillTool } = await server.ssrLoadModule('/src/modules/session/ui/tools/renderers/InstallSkillTool.vue')
  const statuses = []
  const results = ['已安装 Skill: error-helper', '已安装 Skill: research\n安装失败 (report): missing']
  const app = createSSRApp(() => results.map(content => h(InstallSkillTool, {
    toolCall: { name: 'install_skill', tool_call_result: { status: 'success', content } }
  })))
  app.mixin({
    created() {
      if (this.$.type === InstallSkillTool) statuses.push(this.$.setupState.hasFailure)
    }
  })
  await renderToString(app.use(createPinia()).use(createRouter({ history: createMemoryHistory(), routes: [] })))
  assert.deepEqual(statuses, [false, true])
})

test('操作状态查询从实时和历史回执展示结果未知及设备原因', async () => {
  const receipt = {
    operation_id: 'op-fixture', status: 'outcome_unknown', result: {},
    error: { code: 'outcome_unknown', message: 'The operation will not be replayed',
      cause: { code: 'execution_unconfirmed', message: 'The device could not confirm execution' } }
  }
  for (const fields of [
    { status: 'error', error_message: JSON.stringify(receipt), tool_call_result: { content: JSON.stringify(receipt) } },
    { result: [{ type: 'text', text: JSON.stringify(receipt) }] }
  ]) {
    const html = await render({ name: 'operation_status', args: { operation_id: 'op-fixture', wait_seconds: 10 }, ...fields }, {
      defaultExpanded: true
    })
    const [visible, raw] = html.split('<details')
    assert.match(visible, /查看操作状态/)
    assert.match(visible, /执行结果未知/)
    assert.doesNotMatch(visible, /执行失败|outcome_unknown/)
    assert.match(visible, /The operation will not be replayed/)
    assert.match(visible, /The device could not confirm execution/)
    assert.match(raw, /原始结果/)
    assert.doesNotMatch(raw, /^[^>]*\bopen/)
  }
})

test('取消设备操作区分已请求、已取消与结果未知', async () => {
  for (const [receipt, expected] of [
    [{ status: 'cancel_requested' }, '已请求取消'],
    [{ status: 'cancelled', error: { code: 'operation_cancelled', message: '脚本已停止' } }, '操作已取消'],
    [{ status: 'refused' }, '操作被拒绝'],
    [{ status: 'outcome_unknown', error: { message: '请核对设备' } }, '执行结果未知']
  ]) {
    const html = await render({ name: 'operation_cancel', result: [{ type: 'text', text: JSON.stringify(receipt) }] }, {
      appearance: 'timeline', defaultExpanded: true
    })
    const visible = html.split('<details')[0]
    assert.match(visible, /取消设备操作/)
    assert.match(visible, /lucide-square/)
    assert.ok(visible.includes(expected), expected)
    if (receipt.status !== 'cancelled') assert.doesNotMatch(visible, /操作已取消/)
    if (receipt.status === 'cancelled') {
      assert.match(visible, /脚本已停止/)
      assert.match(visible, /tool-status-icon--completed/)
    }
    if (receipt.status === 'refused') assert.match(visible, /tool-status-icon--error/)
    if (receipt.status === 'outcome_unknown') {
      assert.match(visible, /请核对设备/)
      assert.doesNotMatch(visible, /tool-status-icon--completed/)
    }
  }
})
