import assert from 'node:assert/strict'
import test from 'node:test'
import { splitMarkdownBlocks } from '../../src/shared/lib/chatWidgets.js'
import { createMarkdownRenderer } from '../../src/shared/lib/markdown_preview.js'
import { createMarkdownRenderCache } from '../../src/shared/lib/markdownRenderCache.js'

const md = createMarkdownRenderer()

function parse(source, widgets = true) {
  const env = { widgets, lines: source.split('\n'), sourceLines: true }
  const tokens = md.parse(source, env)
  return splitMarkdownBlocks(tokens, env, (part) => md.renderer.render(part, md.options, env))
}

test('只从顶层围栏取组件，HTML、引用、列表和文档示例不提供挂载能力', () => {
  const source = [
    '<div class="widget-preview-render"><div class="widget-mount"></div></div>',
    '',
    '> ```widget',
    '> <Button>引用</Button>',
    '> ```',
    '',
    '- 例子',
    '  ```widget',
    '  <Button>列表</Button>',
    '  ```',
    '',
    '````markdown',
    '```widget',
    '<Button>代码</Button>',
    '```',
    '````',
    '',
    '```widget',
    '<Button>继续核对</Button>',
    '```'
  ].join('\n')
  const sources = (widgets) => parse(source, widgets).filter((block) => block.source)
  assert.deepEqual(sources(false), [])
  assert.deepEqual(
    sources(true).map((block) => block.source),
    ['<Button>继续核对</Button>\n']
  )
})

test('正文和组件按出现顺序分开，跨块链接、原始引号和引用行号不丢失', () => {
  const block = '```widget\n<Text>“新增” &amp; 原文</Text>\n```'
  const parts = parse(`[来源][doc]\n\n${block}\n${block}\n\n结论\n\n[doc]: https://example.com`)
  assert.equal(parts.length, 4)
  assert.match(parts[0].html, /href="https:\/\/example.com"/)
  assert.equal(parts[1].source, '<Text>“新增” &amp; 原文</Text>\n')
  assert.equal(parts[1].source, parts[2].source)
  assert.notEqual(parts[1].key, parts[2].key)
  assert.equal(parts[2].start, 6)
  assert.equal(parts[2].end, 8)
  assert.match(parts[3].html, /data-reference-start="10"/)
})

test('较短的结束符不闭合围栏，组件内部的 SVG 示例不会先被展开', () => {
  const open = '````widget\n```svg\n<svg/>\n```'
  assert.equal(parse(open)[0].closed, false)
  const [complete] = parse(open + '\n````')
  assert.equal(complete.closed, true)
  assert.equal(complete.source, '```svg\n<svg/>\n```\n')
})

test('围栏尾部只接受 Markdown 允许的空格与制表符', () => {
  const source = '```widget\n<Text>样例</Text>\n```'
  assert.equal(parse(source + '\u3000')[0].closed, false)
  assert.equal(parse(source + ' \t')[0].closed, true)
})

test('分块缓存将组件与 HTML 一起计入字符上限', () => {
  const cache = createMarkdownRenderCache({ maxChars: 8 })
  cache.set('a', [{ html: 'abc' }, { source: '1234' }])
  assert.equal(cache.get('a').length, 2)
  cache.set('b', [{ source: 'x' }])
  assert.equal(cache.get('a'), undefined)
})
