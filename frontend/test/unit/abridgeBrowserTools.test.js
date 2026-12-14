import assert from 'node:assert/strict'
import test from 'node:test'
import { projectAbridgeResult } from '../../src/modules/session/model/abridgeToolResult.js'
import { getToolCallStatus, getToolResultParts } from '../../src/modules/session/model/toolCallProjection.js'

const scriptResult = { value: false, output: ['step-log'], steps_completed: 2 }

/** 用真实回执状态判断远端操作是否成功。 */
function project(toolId, content, status = getToolCallStatus({ name: toolId, result: content })) {
  return projectAbridgeResult({ toolId, content, status, parts: getToolResultParts(content) })
}

test('网页读取按来源表分组，无法识别的模式保留原始回执', (t) => {
  const original = Object.getOwnPropertyDescriptor(Object, 'groupBy')
  Object.defineProperty(Object, 'groupBy', { value: undefined, configurable: true })
  t.after(() => original ? Object.defineProperty(Object, 'groupBy', original) : delete Object.groupBy)
  const rows = [
    { table: 0, cells: [{ text: 'a', col_span: 2 }] },
    { table: 1, cells: [{ text: 'b' }] }
  ]
  const { browserTables } = project('browser_read', { status: 'executed', result: { mode: 'tables', rows } })
  assert.deepEqual(Object.values(browserTables), [[rows[0]], [rows[1]]])
  const malformed = project('browser_read', { status: 'executed', result: { mode: 'other' } })
  assert.equal(malformed.browserReadResult, null)
  assert.equal(JSON.parse(malformed.rawResult).result.mode, 'other')
})

test('等待条件只认执行成功的明确匹配结果', () => {
  const wait = (status, matched) => project('browser_wait', { status, result: { matched } }).browserWaitMatched
  assert.equal(wait('executed', true), true)
  assert.equal(wait('executed', false), false)
  assert.equal(wait('failed', true), false)
})

test('脚本保留假值，回读截断结果时使用预览，普通命令仍返回标准输出', () => {
  const script = project('browser_exec', { status: 'executed', result: scriptResult })
  assert.equal(script.browserScriptValue, 'false')
  const preview = { ...scriptResult, value: null, value_truncated: true, value_preview: 'snippet' }
  assert.equal(project('command_status', { status: 'executed', result: preview }).browserScriptValue, 'snippet')
  const command = project('command_status', { status: 'executed', result: { stdout: 'stdout', exit_code: 0 } })
  assert.equal(command.commandOutput, 'stdout')
  assert.equal(command.browserScriptResult, null)
})

test('未执行成功的回执不能把正文或脚本返回值当作成功结果', () => {
  const denied = { status: 'rejected', result: { mode: 'text', text: 'private' } }
  assert.equal(getToolCallStatus({ name: 'browser_read', result: denied }), 'error')
  assert.equal(getToolCallStatus({ name: 'browser_future', result: denied }), 'completed')
  assert.equal(project('browser_read', denied).browserReadResult, null)
  assert.equal(project('browser_exec', { status: 'accepted', result: scriptResult }).browserScriptValue, undefined)
  const receipt = { status: 'outcome_unknown', result: scriptResult, error: { message: 'partial-execution' } }
  const content = [{ type: 'text', text: JSON.stringify(receipt) }]
  const status = getToolCallStatus({ name: 'browser_exec', tool_call_result: { status: 'error', content } })
  assert.equal(status, 'error')
  const projection = project('browser_exec', content, status)
  assert.equal(projection.browserScriptValue, undefined)
  assert.match(projection.browserScriptSummary, /step-log/)
  assert.match(projection.browserScriptSummary, /partial-execution/)
})

test('取消回执区分拒绝、已取消和结果未知，保留设备返回的原因', () => {
  const name = 'operation_cancel'
  const cancelled = { status: 'cancelled', error: { message: 'stopped' } }
  assert.equal(getToolCallStatus({ name, result: cancelled }), 'completed')
  assert.equal(getToolCallStatus({ name, result: { status: 'refused' } }), 'error')
  const error = { message: 'not replayed', cause: { message: 'device offline' } }
  const result = [{ type: 'text', text: JSON.stringify({ status: 'outcome_unknown', error }) }]
  assert.equal(getToolCallStatus({ name, result }), 'incomplete')
  assert.match(project(name, result).operationError, /not replayed[\s\S]*device offline/)
})

test('设备命令超时或异常退出时保留标准输出和错误流', () => {
  const name = 'command_execute'
  const result = { stdout: 'partial-output', stderr: 'partial-error', timed_out: true }
  const receipt = { status: 'executed', result }
  assert.equal(getToolCallStatus({ name, result: receipt }), 'error')
  assert.match(project(name, receipt).commandOutput, /partial-output[\s\S]*partial-error/)
  assert.equal(getToolCallStatus({ name, result: { status: 'executed', result: { exit_code: 1 } } }), 'error')
})

test('只有确认执行成功的文件回执才能提供文件内容', () => {
  const result = { content: 'file-data' }
  assert.deepEqual(project('file_read', { status: 'executed', result }).fileResult, result)
  assert.equal(project('file_read', { status: 'outcome_unknown', result }).fileResult, null)
})
