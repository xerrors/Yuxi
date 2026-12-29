import assert from 'node:assert/strict'
import { resolveObjectURL } from 'node:buffer'
import test, { after, before } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createTestServer } from '../helpers/createTestServer.js'

let downloadBlob, parseDownloadFilename
let server

before(async () => {
  server = await createTestServer({
    root: fileURLToPath(new URL('../..', import.meta.url)),
    server: { middlewareMode: true },
    appType: 'custom'
  })
  ;({ downloadBlob, parseDownloadFilename } = await server.ssrLoadModule('/src/shared/lib/file_utils.js'))
})

after(async () => {
  await server?.close()
})

test('下载失败时保留原错误和预览地址，释放下载专用的地址', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const blob = new Blob(['<doc/>'], { type: 'application/xml' })
  const previewUrl = URL.createObjectURL(blob)
  const previousDocument = globalThis.document
  t.after(() => {
    URL.revokeObjectURL(previewUrl)
    if (previousDocument === undefined) delete globalThis.document
    else globalThis.document = previousDocument
  })
  const error = new Error('下载被阻止')
  const link = { click() { throw error }, remove: t.mock.fn() }
  globalThis.document = { createElement: () => link, body: { appendChild() {} } }

  assert.throws(() => downloadBlob(blob, '无扩展名'), error)
  assert.equal(link.download, '无扩展名')
  assert.equal(link.remove.mock.callCount(), 1)
  assert.equal(resolveObjectURL(link.href).type, 'application/xml')
  t.mock.timers.tick(0)
  assert.equal(resolveObjectURL(link.href), undefined)
  assert.equal(resolveObjectURL(previewUrl).size, blob.size)
})

test('parseDownloadFilename 在 filename* 与 filename 并存时优先解码 UTF-8 filename*', () => {
  assert.equal(
    parseDownloadFilename(
      "attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A.txt; filename=\"fallback.txt\""
    ),
    '报告.txt'
  )
})

test('parseDownloadFilename 解码普通 filename 的 percent encoding', () => {
  assert.equal(
    parseDownloadFilename('attachment; filename="report%20final.txt"'),
    'report final.txt'
  )
  assert.equal(
    parseDownloadFilename("attachment; filename='encoded%20report.txt'"),
    'encoded report.txt'
  )
})

test('parseDownloadFilename 缺失 header 返回空字符串', () => {
  assert.equal(parseDownloadFilename(null), '')
  assert.equal(parseDownloadFilename(''), '')
})

test('parseDownloadFilename 对 malformed percent encoding 回退 ASCII filename', () => {
  assert.equal(
    parseDownloadFilename(
      'attachment; filename*=UTF-8\'\'bad%ZZ; filename="fallback.txt"'
    ),
    'fallback.txt'
  )
})

test('parseDownloadFilename 对 malformed 普通 filename 保留原值', () => {
  assert.equal(
    parseDownloadFilename('attachment; filename="report%ZZ.txt"'),
    'report%ZZ.txt'
  )
})
