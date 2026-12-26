import assert from 'node:assert/strict'
import test from 'node:test'

import { assistantScheduleTemplates } from '../../src/modules/agents/model/assistantScheduleTemplates.js'

test('计划建议只提供日报和 Dreaming 草稿，不携带创建动作', () => {
  assert.deepEqual(assistantScheduleTemplates.map(template => template.title), ['日报', 'Dreaming'])
  for (const template of assistantScheduleTemplates) {
    assert.match(template.prompt, /确认后再创建计划/u)
    assert.ok(template.description)
    assert.ok(!('cron_expression' in template))
  }
})
