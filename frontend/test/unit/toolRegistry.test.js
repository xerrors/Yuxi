import assert from 'node:assert/strict'
import test from 'node:test'

import { parseToolCallArgs } from '../../src/modules/session/ui/tools/toolRegistry.js'

test('parseToolCallArgs 以显式 args 值为准并支持对象参数', () => {
  const objectArgs = { query: 'object' }

  assert.deepEqual(parseToolCallArgs({ args: { query: 'args' } }), { query: 'args' })
  assert.strictEqual(parseToolCallArgs({ args: objectArgs }), objectArgs)
  assert.deepEqual(parseToolCallArgs({ function: { arguments: '{"query":"function"}' } }), {
    query: 'function'
  })
})

test('parseToolCallArgs 对空字符串和 malformed JSON 不回退到 function.arguments', () => {
  const functionArgs = { function: { arguments: '{"query":"function"}' } }

  assert.deepEqual(parseToolCallArgs({ args: '', ...functionArgs }), {})
  assert.deepEqual(parseToolCallArgs({ args: '{', ...functionArgs }), {})
})
