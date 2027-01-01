import assert from 'node:assert/strict'
import test from 'node:test'

import { createTestServer } from '../helpers/createTestServer.js'

const KNOWLEDGE_PATH = '/api/v1/knowledge/tools/query_kb'

test('知识库公开端点只在能力明确为 true 时列入', async () => {
  const server = await createTestServer({
    server: { middlewareMode: true, hmr: false },
    appType: 'custom'
  })
  try {
    const { publicApiEndpoints } = await server.ssrLoadModule('/src/apis/apikey_api.js')
    for (const knowledgeEnabled of [undefined, null, false, 'true']) {
      const paths = publicApiEndpoints(knowledgeEnabled).map((item) => item.path)
      assert.equal(paths.some((path) => path.includes('/knowledge/')), false, String(knowledgeEnabled))
      assert.ok(paths.every((path) => path.startsWith('/api/v1/agents/')))
    }
    const enabled = publicApiEndpoints(true)
    assert.ok(enabled.some((item) => item.path === KNOWLEDGE_PATH))
    assert.equal(enabled.filter((item) => item.path.includes('/knowledge/')).length, 5)
    assert.equal(
      new Set(enabled.map((item) => `${item.method} ${item.path}`)).size,
      enabled.length
    )
  } finally {
    await server.close()
  }
})
