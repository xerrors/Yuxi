import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import MarkdownIt from 'markdown-it'
import { isClosedFence, isWidgetFence } from '../../src/shared/lib/chatWidgets.js'
import { parseWidget, widgetCatalog } from '../../src/shared/lib/widgetParser.js'

const root = fileURLToPath(
  new URL('../../../backend/yuxi/modules/extensions/skills/builtin/chat-widgets/', import.meta.url)
)
const files = readdirSync(root, { recursive: true })
  .filter((path) => path.endsWith('.md'))
  .map((path) => ({ path, source: readFileSync(join(root, path), 'utf8') }))

test('根说明和配套参考中的组件示例均为可解析的完整围栏', () => {
  const markdown = new MarkdownIt()
  const covered = new Set()
  function collect(node) {
    if (typeof node === 'string') return
    covered.add(node.type)
    node.children?.forEach(collect)
  }
  for (const { path, source } of files) {
    const lines = source.split('\n')
    const examples = markdown.parse(source, {}).filter(isWidgetFence)
    assert.ok(examples.length, `${path} 缺少完整示例`)
    for (const example of examples) {
      const location = `${path}:${example.map[0] + 1}`
      assert.ok(isClosedFence(example, lines), location)
      assert.doesNotThrow(() => collect(parseWidget(example.content)), location)
    }
  }
  for (const type of [
    'Text',
    'Grid',
    'Button',
    'Image',
    'Pin',
    'svg',
    'Chart',
    'Table',
    'Timeline'
  ]) {
    assert.ok(covered.has(type), `缺少 ${type} 示例`)
  }
})

test('Skill 速查表与组件目录的标签和属性一致', () => {
  const signatures = {}
  for (const { source } of files) {
    for (const [, tags, fields] of source.matchAll(/^\| (`\w+`(?:、`\w+`)*) \| ([^|]+) \|/gm)) {
      for (const tag of tags.replaceAll('`', '').split('、')) {
        assert.ok(!Object.hasOwn(signatures, tag), `${tag} 重复定义`)
        signatures[tag] = fields === '—' ? [] : fields.slice(1, -1).split(' ').sort()
      }
    }
  }
  const catalog = Object.entries(widgetCatalog).map(([tag, { props }]) => [tag, [...props].sort()])
  assert.deepEqual(signatures, Object.fromEntries(catalog))
})

test('图表速查表中的每行数据适用于同行列出的每种图形', () => {
  const guide = files.find(({ path }) => path === join('references', 'data.md'))
  const examples = guide.source.matchAll(/^\| [^|]+ \| ([a-zA-Z、]+) \| `(\[.*?\])`/gm)
  const covered = new Set()
  for (const [, kinds, row] of examples) {
    const columns = JSON.stringify(JSON.parse(row).map((_, i) => `列${i + 1}`))
    for (const kind of kinds.split('、')) {
      const source = `<Chart kind="${kind}" label="样例" columns={${columns}} data={[${row}]} />`
      assert.doesNotThrow(() => parseWidget(source), source)
      covered.add(kind)
    }
  }
  assert.equal(covered.size, 23)
})
