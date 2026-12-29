import assert from 'node:assert/strict'
import { getEventListeners } from 'node:events'
import test from 'node:test'
import { createRenderer, h, nextTick, reactive, ssrContextKey } from 'vue'
import { defaultStyles, generate, generatedAvatar, imageUrl } from '../../src/shared/lib/avatar/generator.js'
import { createTestServer } from '../helpers/createTestServer.js'

test('相同头像复用，身份、风格、色卡、形状和明暗切换保持原生输出', () => {
  assert.deepEqual(defaultStyles, { user: 'notionists', agent: 'lorelei', session: 'gaze' })
  const base = { style: 'glyphs', seed: 'user:a', preset: 'soft', shape: 'circle', dark: 'auto' }
  const image = generatedAvatar(base, false)
  assert.ok(generatedAvatar({ ...base }, false) === image)
  for (const change of [
    ...['glyphs', 'clay', 'shape-grid', 'lorelei', 'notionists', 'gaze'].map(style => ({ style })),
    { seed: 'user:b' }, { preset: 'heritage' }, { shape: 'square' }, { dark: 'off' }
  ]) {
    for (const dark of [false, true]) {
      const options = { ...base, ...change }
      assert.ok(generatedAvatar(options, dark).url === imageUrl(generate(options, dark)))
    }
  }
  assert.throws(() => generatedAvatar({ ...base, style: 'unknown' }, false), RangeError)
})

test('只有失败图片监听网络恢复，换源和卸载取消旧图重试', async t => {
  const server = await createTestServer({ server: { middlewareMode: true }, plugins: [{
    name: 'avatar-theme', enforce: 'pre',
    load(id) {
      if (id.endsWith('/src/shared/model/theme.js')) return 'export const useThemeStore = () => ({ isDark: false })'
    }
  }] })
  t.after(() => server.close())
  const { default: Avatar } = await server.ssrLoadModule('/src/shared/ui/FallbackAvatar.vue')
  const props = reactive({ kind: 'agent', seed: 0, src: '' })
  const child = { ...Avatar, setup(props, context) {
    state = Avatar.setup(props, context)
    return () => null
  } }
  let state
  const renderer = createRenderer({
    createComment: () => ({}), insert() {}, remove() {}, parentNode() {}, nextSibling() {}
  })
  const app = renderer.createApp(() => h(child, props))
  app.provide(ssrContextKey, { modules: new Set() })
  globalThis.window = new EventTarget()
  let mounted = true
  t.after(() => {
    if (mounted) app.unmount()
    delete globalThis.window
  })
  app.mount({})
  const listeners = () => getEventListeners(window, 'online').length
  assert.equal(listeners(), 0)
  assert.ok(state.source.value.url.startsWith('data:image/svg+xml'))
  props.src = '/avatar-a'
  await nextTick()
  const previous = new EventTarget()
  state.imageElement.value = previous
  state.handleImageError({ target: previous })
  assert.equal(listeners(), 1)
  window.dispatchEvent(new Event('online'))
  assert.equal(state.isFallback.value, false)
  assert.equal(listeners(), 0)
  state.handleImageError({ target: previous })
  props.src = '/avatar-b'
  await nextTick()
  state.imageElement.value = new EventTarget()
  state.handleImageError({ target: previous })
  assert.equal(state.source.value.url, props.src)
  assert.equal(listeners(), 0)
  state.handleImageError({ target: state.imageElement.value })
  app.unmount()
  mounted = false
  assert.equal(listeners(), 0)
})
