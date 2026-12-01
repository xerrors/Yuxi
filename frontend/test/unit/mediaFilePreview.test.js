import assert from 'node:assert/strict'
import test from 'node:test'
import { normalizePreviewResponse } from '../../src/shared/lib/file_preview.js'

test('音视频预览保留原件的字节与媒体类型', async (t) => {
  globalThis.window = { URL }
  t.after(() => { delete globalThis.window })

  for (const [mediaType, previewType] of [
    ['audio/mpeg', 'audio'],
    ['audio/wav', 'audio'],
    ['video/mp4', 'video'],
    ['video/webm', 'video']
  ]) {
    const original = new Uint8Array([1, 2, 3, 4])
    const response = new Response(original, { headers: { 'content-type': mediaType } })
    const preview = await normalizePreviewResponse(response, { path: '/file.bin' })
    t.after(() => URL.revokeObjectURL(preview.previewUrl))
    assert.equal(preview.status, 'ready')
    assert.equal(preview.previewType, previewType)
    const blob = await (await fetch(preview.previewUrl)).blob()
    assert.equal(blob.type, mediaType)
    assert.deepEqual(new Uint8Array(await blob.arrayBuffer()), original)
  }
})
