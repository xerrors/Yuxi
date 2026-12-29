import assert from 'node:assert/strict'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { after, before, test } from 'node:test'
import { createTestServer } from '../helpers/createTestServer.js'
import { itemsToMessages } from '../../src/modules/session/model/agentItems.js'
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

test('历史工具专名只用于分组摘要，卡片优先查完整目录，再回退到内置选项', async () => {
  const { default: Group } = await server.ssrLoadModule('/src/modules/session/ui/ToolCallsGroupComponent.vue')
  const pinia = createPinia()
  const store = useAgentStore(pinia)
  store.selectedAgentId = 'a'
  store.agents = [{ agent_id: 'a', configurable_items: {
    tools: { options: [{ key: 'custom', name: '内置工具名' }] }
  } }]
  const toolCall = { function: { name: 'custom', arguments: '{}' }, display_label: '  历史专名  ' }
  const entries = [
    { type: 'reasoning', key: 'r', content: '核对' },
    { type: 'tool', key: 't', toolCall }
  ]
  for (const metadata of [[{ slug: 'custom', name: '目录工具名' }], []]) {
    store.toolMetadata = metadata
    const html = await renderToString(createSSRApp(Group, { entries, isActive: true }).use(pinia))
    assert.match(html, /aria-label="历史专名"/)
    assert.ok(html.includes(metadata.length ? '目录工具名' : '内置工具名'))
  }
})

const excerpt = { start_line: 3, end_line: 3, content: '3\t文档 <片段>' }
for (const [name, result] of [
  ['open_kb_document', { ...excerpt, total_lines: 5 }],
  ['find_kb_document', { windows: [{ ...excerpt, matched_lines: [3] }], total_matches: 1 }]
]) {
  test(`${name} 展示 MCP 返回的原文行，隐藏传输格式`, async () => {
    const call = { call_id: 'read', status: 'completed', yuxi: { run_id: 'run' } }
    const [message] = itemsToMessages([
      { ...call, type: 'function_call', id: 'call', name, arguments: '{}' },
      { ...call, type: 'function_call_output', id: 'output', output: [{ type: 'input_text', text: JSON.stringify(result) }] }
    ])
    const html = await render(message.tool_calls[0], { defaultExpanded: true })
    assert.match(html, /3\t文档 &lt;片段&gt;/)
    assert.doesNotMatch(html, /input_text|start_line|matched_lines/)
  })
}

test('历史工具结果保留知识库名称、嵌套片段和图谱实体', async () => {
  const kb = { name: '操作手册', description: '装配工序' }
  const list = await render(
    { name: 'list_kbs', result: { knowledge_bases: [kb] } },
    { defaultExpanded: true }
  )
  assert.match(list, /操作手册/)
  assert.match(list, /装配工序/)

  const hit = { content: '校准步骤', metadata: { source: '校准.md' } }
  const external = { content: '外部摘录', metadata: { source: 42, filename: '读数.md' } }
  const payload = { data: { chunks: [hit, external] }, entities: [{ entity_name: '压力计' }] }
  const query = await render(
    { name: 'query_kb', result: [{ type: 'text', text: JSON.stringify(payload) }] },
    { defaultExpanded: true }
  )
  assert.match(query, /校准\.md/)
  assert.match(query, /读数\.md/)
  assert.match(query, /压力计/)
})

test('文件搜索和文档查找收到残缺结果或多块错误时保留原始提示', async () => {
  const list = await render(
    { name: 'list_kbs', result: { knowledge_bases: [null], error: '列表读取失败' } },
    { defaultExpanded: true }
  )
  assert.match(list, /列表读取失败/)
  const query = await render(
    { name: 'query_kb', result: [{ type: 'text', text: '查询中断' }, { type: 'text', text: '请重试' }] },
    { defaultExpanded: true }
  )
  assert.match(query, /查询中断[\s\S]*请重试/)
  const search = await render(
    { name: 'search_file', args: {}, result: { files: [null], error: '检索失败' } },
    { defaultExpanded: true }
  )
  assert.match(search, /检索失败/)
  const renderResult = (result) => render({ name: 'find_kb_document', args: {}, result }, { defaultExpanded: true })
  const invalid = { windows: [null], error: '读取失败' }
  const malformed = await renderResult([{ type: 'input_text', text: JSON.stringify(invalid) }])
  assert.match(malformed, /读取失败/)
  const parts = await renderResult([{ type: 'text', text: '{not-json' }, { type: 'text', text: 'retry later' }])
  assert.match(parts, /\{not-json[\s\S]*retry later/)
})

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
