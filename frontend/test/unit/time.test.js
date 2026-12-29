import assert from 'node:assert/strict'
import test from 'node:test'

import { compareCreatedAtDesc, formatChatTime } from '../../src/shared/lib/time.js'

test('对话时间按上海时区判断当天和跨年', () => {
  const now = '2026-01-01T01:00:00+08:00'
  assert.equal(formatChatTime('2025-12-31T16:05:00Z', now), '00:05')
  assert.equal(formatChatTime('2025-12-01T00:00:00Z', now), '2025-12-01')
})

test('无效输入返回空字符串', () => {
  assert.equal(formatChatTime(null), '')
  assert.equal(formatChatTime(''), '')
})

test('创建时间倒序排列，相同时间保留顺序，缺失和无效时间排在末尾', () => {
  const times = [null, 0, 'invalid', '2026-01-01T00:00:00Z', '2026-01-01T08:00:00+08:00']
  const rows = times.map((created_at) => ({ created_at }))
  rows.sort(compareCreatedAtDesc)
  assert.deepEqual(rows.map((row) => row.created_at), [times[3], times[4], 0, null, 'invalid'])
})
