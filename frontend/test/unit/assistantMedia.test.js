import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import test, { before, after } from 'node:test'
import { createRenderer, h, nextTick, reactive, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createTestServer } from '../helpers/createTestServer.js'
import { conversationItemsToMessages, isRemoteMediaPart } from '../../src/modules/session/model/assistantMessages.js'

const media = { type: 'image', path: '/home/user/workspace/photo.png', name: 'photo.png', mime_type: 'image/png', size: 68 }
let server, component, grouping, threadApi
const originalStorage = globalThis.localStorage
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  ;({ default: component } = await server.ssrLoadModule('/src/modules/session/ui/AssistantMessageMedia.vue'))
  ;({ getMessageGroupDisplayItems: grouping } = await server.ssrLoadModule('/src/modules/session/model/messageGrouping.js'))
  ;({ threadApi } = await server.ssrLoadModule('/src/apis/agent_api.js'))
})
after(async () => {
  await server?.close()
  if (originalStorage === undefined) delete globalThis.localStorage
  else globalThis.localStorage = originalStorage
})

test('主聊天按交付顺序保留每段媒体和文字，重复交付同一文件也独立展示', () => {
  const parts = [{ type: 'text', text: '前文' }, media, { type: 'text', text: '后文' },
    { ...media, type: 'file', name: 'report.pdf' }, { ...media, type: 'audio' },
    { ...media, type: 'video' }, media]
  const response = parts.map((part, index) => ({
    id: `42:send:part:${index}`, type: 'message', role: 'assistant', source_message_id: 42, source_index: index,
    parts: [part], content: part.type === 'text' ? [{ type: 'output_text', text: part.text }] : []
  })).reverse()
  const projected = conversationItemsToMessages(response)
  assert.deepEqual(grouping({ messages: projected }).map(item => item.message.parts), parts.map(part => [part]))
  assert.deepEqual(projected.map(item => item.content), ['前文', '', '后文', '', '', '', ''])
  assert.deepEqual(projected.map(item => item.id), parts.map((_, index) => `42:send:part:${index}`))
})

/** 装配完整媒体 SFC 的响应式生命周期，外部替身仅放在文件 HTTP 边界。 */
function mountMedia(t, part = media) {
  const props = reactive({ part, threadId: 'thread' })
  let state
  const renderer = createRenderer({
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
    insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
    parentNode: () => null, nextSibling: () => null
  })
  const app = renderer.createApp({ setup() {
    state = component.setup(props, { expose() {}, emit() {} })
    return () => null
  } })
  app.provide(ssrContextKey, {})
  app.mount({})
  t.after(() => app.unmount())
  return { props, state, app }
}

test('媒体读取使用当前线程鉴权下载，图片得到实际响应字节且卸载释放 URL', async (t) => {
  t.mock.method(threadApi, 'downloadThreadArtifact', async (thread, path) => {
    assert.equal(thread, 'thread')
    assert.equal(path, media.path)
    return new Response('verified bytes', { headers: { 'content-type': 'image/png' } })
  })
  const { state, app } = mountMedia(t)
  await setImmediate()
  assert.equal(state.loading.value, false)
  const url = state.sourceUrl.value
  assert.equal(await (await fetch(url)).text(), 'verified bytes')
  app.unmount()
  await assert.rejects(fetch(url), TypeError)
})

test('音视频在播放时才读取媒体字节，普通文件等待用户操作', async (t) => {
  const download = t.mock.method(threadApi, 'downloadThreadArtifact', async () => new Response('media bytes'))
  for (const type of ['audio', 'video']) {
    const before = download.mock.callCount()
    const { state } = mountMedia(t, { ...media, type })
    await setImmediate()
    assert.equal(download.mock.callCount(), before)
    await state.playLocalMedia()
    assert.equal(await (await fetch(state.sourceUrl.value)).text(), 'media bytes')
  }
  const { state } = mountMedia(t, { ...media, type: 'file' })
  await setImmediate()
  assert.equal(state.sourceUrl.value, '')
  assert.equal(state.loading.value, false)
})

test('媒体读取失败可重试，解码失败保留明确错误和下载字节', async (t) => {
  let available = false
  t.mock.method(threadApi, 'downloadThreadArtifact', async () => {
    if (!available) throw new Error('404')
    return new Response('audio', { headers: { 'content-type': 'audio/wav' } })
  })
  const { state } = mountMedia(t, { ...media, type: 'audio' })
  await state.playLocalMedia()
  assert.equal(state.sourceUrl.value, '')
  assert.match(state.error.value, /无法加载媒体/)
  available = true
  await state.loadMedia()
  assert.equal(await (await fetch(state.sourceUrl.value)).text(), 'audio')
  assert.equal(state.error.value, '')
  state.handlePlaybackError()
  assert.match(state.error.value, /下载文件/)
  assert.equal(await (await fetch(state.sourceUrl.value)).text(), 'audio')
})

test('流式更新重新解析同一附件描述时保留已加载媒体，不中断播放或重下图片', async (t) => {
  const download = t.mock.method(threadApi, 'downloadThreadArtifact', async () => new Response('media bytes'))
  for (const type of ['image', 'audio', 'video']) {
    const { state, props } = mountMedia(t, { ...media, type })
    if (type !== 'image') await state.playLocalMedia()
    await setImmediate()
    const url = state.sourceUrl.value
    const count = download.mock.callCount()
    props.part = structuredClone({ ...media, type })
    await nextTick()
    await setImmediate()
    assert.equal(state.sourceUrl.value, url)
    assert.equal(download.mock.callCount(), count)
    assert.equal(await (await fetch(url)).text(), 'media bytes')
  }
})

test('切换到公网媒体时取消下载，迟到的本地响应不能覆盖新地址', async (t) => {
  let release, signal
  t.mock.method(threadApi, 'downloadThreadArtifact', (_thread, _path, requestedSignal) => {
    signal = requestedSignal
    return new Promise(resolve => { release = resolve })
  })
  const { state, props } = mountMedia(t, { ...media, type: 'video' })
  const playing = state.playLocalMedia()
  props.part = { type: 'video', url: 'https://media.example.com/movie', name: 'movie' }
  await nextTick()
  assert.equal(signal.aborted, true)
  release(new Response('stale media'))
  await playing
  assert.equal(state.sourceUrl.value, props.part.url)
  assert.equal(state.loading.value, false)
})

test('媒体渲染器仅接受有效的公网图片、音频和视频地址', () => {
  const parts = ['image', 'audio', 'video'].map(type => ({ type, url: `https://media.example.com/${type}`, name: type }))
  assert.ok(parts.every(isRemoteMediaPart))
  assert.ok(isRemoteMediaPart({ ...parts[0], url: 'https://media.example.com/\ufeff', name: '\ufeff' }))
  for (const part of [
    { ...parts[0], url: 'javascript:alert(1)' },
    { ...parts[1], url: 'data:audio/wav;base64,AAAA' },
    { ...parts[2], url: 'file:///etc/passwd' },
    { ...parts[0], url: '//media.example.com/image' },
    { ...parts[0], url: 'https://user:password@media.example.com/image' },
    { ...parts[0], url: 'https://media.example.com/a b.png' },
    { ...parts[0], url: 'https://media.example.com/a\u0085b.png' },
    { ...parts[0], url: 'https://media.example.com/a\u0001b.png' },
    { ...parts[0], path: media.path },
    { ...parts[0], type: 'file' },
    { ...parts[0], name: '' },
    { ...parts[0], name: '\u0085' }
  ]) assert.equal(isRemoteMediaPart(part), false)
})

test('损坏的远程媒体显示链接错误且没有本地文件入口', async (t) => {
  const download = t.mock.method(threadApi, 'downloadThreadArtifact', async () => new Response('artifact'))
  for (const url of ['https://assets%20cdn.example/logo.png', 'https://charts.2026/chart.png']) {
    const props = { threadId: 'thread', part: { type: 'image', url, name: '图表' } }
    const html = await renderToString(h(component, props))
    assert.match(html, /role="alert"[^>]*>媒体链接无效。/)
    assert.doesNotMatch(html, /<button|<img|<a\s/)
  }
  assert.equal(download.mock.callCount(), 0)
})

test('远程媒体按 Unicode 码点接受 8192 字的原链接，超限时显示错误', async (t) => {
  const prefix = 'https://media.example.com/photo.png?signature=%2B#'
  const url = prefix + '𠮷'.repeat(8192 - prefix.length)
  const part = { type: 'image', name: '照片', url }
  const { state, props } = mountMedia(t, part)
  assert.equal(state.sourceUrl.value, url)

  props.part = { ...part, url: url + 'a' }
  await nextTick()
  assert.equal(state.invalidRemote.value, true)
  assert.equal(state.sourceUrl.value, '')
})
