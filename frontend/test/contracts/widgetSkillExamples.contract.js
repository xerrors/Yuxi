import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { parseWidget } from '../../src/shared/lib/chatWidgets.js'

test('Skill 的所有完整 widget 示例都能解析', () => {
  const path = new URL(
    '../../../backend/yuxi/modules/extensions/skills/builtin/chat-widgets/SKILL.md',
    import.meta.url
  )
  const markdown = readFileSync(path, 'utf8')
  const examples = [...markdown.matchAll(/^```widget\n([\s\S]*?)\n```$/gm)]
  const types = examples.map(match => parseWidget(match[1]).type)
  assert.deepEqual(types.sort(), ['Chart', 'Form', 'ImageGroup'])
})
