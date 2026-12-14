import assert from 'node:assert/strict'
import test from 'node:test'

import { renderSvgBlocks } from '../../src/shared/lib/svgRenderer.js'

test('多个 SVG 围栏各自展开，压缩图中空行并保留相邻正文', () => {
  const result = renderSvgBlocks(
    'before\n```svg\n<svg>\n<circle/>\n\n<text>`code`</text>\n</svg>\n```\nbetween\n~~~SVG\n<svg><rect/></svg>\n~~~\nafter'
  )
  assert.doesNotMatch(result, /```|~~~/)
  const lines = result.split('\n')
  assert.deepEqual([lines[0], lines[2], lines[4]], ['before', 'between', 'after'])
  assert.ok(lines[1].includes('<svg><circle/><text>`code`</text></svg>'))
  assert.ok(lines[3].includes('<svg><rect/></svg>'))
})

test('保留普通代码和流式输入中尚未闭合的 SVG 围栏', () => {
  const source = '```python\nprint(1)\n```\n\n```svg\n<svg>'
  assert.equal(renderSvgBlocks(source), source)
})
