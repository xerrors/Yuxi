import assert from 'node:assert/strict'
import test from 'node:test'
import {
  getCommandResult,
  getToolCallDisplayStatus,
  getToolCallResultContent,
  getToolResultParts,
  parseToolCallResult,
  unwrapToolResultContent
} from '../../src/modules/session/model/toolCallProjection.js'

test('正文提取保留实时优先级，结构解析继续保留零、false 与失败契约', () => {
  for (const content of [0, false, { rows: [1, 2] }, '普通文本', '']) {
    const call = { tool_call_result: { content }, result: '旧结果' }
    assert.equal(getToolCallResultContent(call), content)
  }
  assert.equal(getToolCallResultContent({ result: '历史结果' }), '历史结果')
  assert.equal(parseToolCallResult({ result: '普通文本' }), null)
  assert.equal(parseToolCallResult({ result: '' }), null)
  assert.equal(parseToolCallResult({ result: '0' }), 0)
  assert.equal(parseToolCallResult({ result: false }), false)
  assert.deepEqual(parseToolCallResult({ result: '{"rows":[1,2]}' }), { rows: [1, 2] })
})

test('图片块共享同一来源规则，文本和未知块保留原顺序', () => {
  const source = 'data:image/png;base64,cGljdHVyZQ=='
  for (const image of [
    { type: 'image', base64: 'cGljdHVyZQ==', mime_type: 'image/png' },
    { type: 'image', data: 'cGljdHVyZQ==', mimeType: 'image/png' },
    { type: 'image_url', image_url: { url: source } },
    { type: 'input_image', image_url: source }
  ]) {
    const content = [{ type: 'input_text', text: '开始' }, image, { other: '保留' }]
    const expected = [
      { text: '开始' },
      { image: true, src: source },
      { text: '{\n  "other": "保留"\n}' }
    ]
    assert.deepEqual(getToolResultParts(content), expected)
    assert.deepEqual(getToolResultParts(JSON.stringify(content)), expected)
  }
})

test('裸图片 URL 仅在生成图片工具启用，通用结果保留普通链接和对象', () => {
  for (const source of [
    'https://example.com/image.png',
    '/api/v1/agents/sessions/example/artifacts/image.png'
  ]) {
    assert.deepEqual(getToolResultParts(source), [{ text: source }])
    assert.deepEqual(getToolResultParts(source, { imageUrls: true }), [
      { image: true, src: source }
    ])
  }
  for (const content of [0, false, null, { rows: [1, 2] }, [1, 2]]) {
    const text = typeof content === 'object' ? JSON.stringify(content, null, 2) : String(content)
    assert.deepEqual(getToolResultParts(content), [{ text }])
  }
})

test('无效图片来源显示失败占位，编码和危险协议不进入文本', () => {
  for (const image of [
    { type: 'image', base64: 'private-payload' },
    { type: 'image_url', image_url: { url: 'javascript:alert(1)' } },
    { type: 'input_image', image_url: '//outside.example/image.png' },
    { type: 'image', url: 'file:///tmp/image.png' }
  ]) {
    assert.deepEqual(getToolResultParts([image]), [{ image: true, src: '' }])
  }
})

test('MCP 文本信封解包为内嵌 JSON，恢复知识库工具被误判为空结果的结构', () => {
  const kbs = [{ kb_id: 'kb_1', name: '演示库', description: '全部为虚构演示数据' }]
  // 实时 MCP 形态：type=text；持久化形态：type=input_text
  for (const type of ['text', 'input_text']) {
    const envelope = [{ type, text: JSON.stringify(kbs) }]
    assert.deepEqual(unwrapToolResultContent(envelope), kbs)
    assert.deepEqual(unwrapToolResultContent(JSON.stringify(envelope)), kbs)
  }
  // 内嵌对象解析为结构化结果，普通文本信封保持字符串
  assert.deepEqual(unwrapToolResultContent([{ type: 'text', text: '{"results":[1]}' }]), {
    results: [1]
  })
  assert.equal(unwrapToolResultContent([{ type: 'text', text: '仅提示文本' }]), '仅提示文本')
  // 多个文本块按顺序解析，保留各自的解析结果
  assert.deepEqual(
    unwrapToolResultContent([{ type: 'text', text: '[1]' }, { type: 'input_text', text: '"b"' }]),
    [[1], 'b']
  )
  // 非信封数组与已结构化数据不被误改
  const rows = [{ rows: [1, 2] }, { other: '保留' }]
  assert.deepEqual(unwrapToolResultContent(rows), rows)
  assert.deepEqual(unwrapToolResultContent({ kb_id: 'kb_1' }), { kb_id: 'kb_1' })
})

test('后台命令回执区分工具返回和进程退出，列表不继承单条命令的失败状态', () => {
  const running = { command_id: 'abc', status: 'running', output: 'start', exit_code: null }
  const call = { name: 'execute', tool_call_result: { content: JSON.stringify(running) } }
  assert.deepEqual(getCommandResult(call), running)
  assert.equal(getToolCallDisplayStatus(call), 'completed')
  const failed = { ...running, status: 'exited', exit_code: 7 }
  assert.equal(getToolCallDisplayStatus({ name: 'execute', result: JSON.stringify(failed) }), 'error')
  const wait = { name: 'wait_command', result: [{ type: 'text', text: JSON.stringify(failed) }] }
  assert.equal(getToolCallDisplayStatus(wait), 'error')
  assert.equal(getToolCallDisplayStatus({ ...wait, result: [failed] }), 'completed')
  assert.equal(getCommandResult({ name: 'execute', result: 'ok' }), null)
})

test('调用、ToolMessage 或结果本身失败时，有返回内容也不能算成功', () => {
  assert.equal(getToolCallDisplayStatus({ status: 'failed', result: 'output' }), 'error')
  assert.equal(getToolCallDisplayStatus({ tool_call_result: { status: 'error', content: 'output' } }), 'error')
  assert.equal(getToolCallDisplayStatus({
    tool_call_result: { status: 'success', content: '{"status":"error"}' }
  }), 'error')
  assert.equal(getToolCallDisplayStatus({ status: 'incomplete' }), 'incomplete')
  for (const result of [0, false, { rows: [{ status: 'error' }] }]) {
    assert.equal(getToolCallDisplayStatus({ result }), 'completed')
  }
})

test('搜索额度错误区别于零结果，普通工具的同名字段不影响调用状态', () => {
  const result = { results: [], error: 'quota exceeded' }
  assert.equal(getToolCallDisplayStatus({ name: 'web_search', result }), 'error')
  assert.equal(getToolCallDisplayStatus({ name: 'web_search', result: { results: [] } }), 'completed')
  assert.equal(getToolCallDisplayStatus({ name: 'unknown_tool', result }), 'completed')
})
