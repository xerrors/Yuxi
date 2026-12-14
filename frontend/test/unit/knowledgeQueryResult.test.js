import assert from 'node:assert/strict'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { after, before, test } from 'node:test'
import { createTestServer } from '../helpers/createTestServer.js'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

let server
let QueryResultChunk

before(async () => {
  server = await createTestServer({
    root: path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..'),
    server: { middlewareMode: true }
  })
  ;({ default: QueryResultChunk } = await server.ssrLoadModule(
    '/src/modules/knowledge/ui/QueryResultChunk.vue'
  ))
})

after(async () => server?.close())

/** 渲染实际检索片段，验证不可信文本的转义。 */
function render(chunk) {
  return renderToString(createSSRApp({ render: () => h(QueryResultChunk, { chunk, index: 0 }) }))
}

test('高亮和完整正文中的 HTML 不会作为标签执行', async () => {
  const html = await render({
    score_type: 'bm25',
    score: 4,
    content: '<script>alert(1)</script>完整正文',
    highlights: [
      [
        { text: '<img src=x onerror=alert(1)>', matched: false },
        { text: 'Milvus', matched: true }
      ]
    ]
  })
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/)
  const fullText = await render({ content: '<script>alert(1)</script>完整正文' })
  assert.match(fullText, /&lt;script&gt;alert\(1\)&lt;\/script&gt;完整正文/)
  assert.doesNotMatch(fullText, /<script/)
  assert.doesNotMatch(html, /<script|<img/)
})
