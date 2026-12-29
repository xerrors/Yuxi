import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createPinia, disposePinia } from 'pinia'
import { compile, createRenderer, ssrContextKey } from 'vue'
import { parse } from 'vue/compiler-sfc'
import { message } from 'ant-design-vue'
import { createTestServer } from '../helpers/createTestServer.js'

test('OCR 设置和选择器共用目录，失败后展开重试，刷新不覆盖表单', async t => {
  const server = await createTestServer({ server: { middlewareMode: true } })
  const pinia = createPinia()
  let app, panel, selector
  t.after(async () => {
    app?.unmount()
    disposePinia(pinia)
    await server.close()
  })
  const { default: Settings } = await server.ssrLoadModule('/src/modules/settings/ui/OCRSettingsSection.vue')
  const { default: Selector } = await server.ssrLoadModule('/src/modules/settings/ui/OCRSelector.vue')
  const { ocrApi, configOptionsApi, configApi } = await server.ssrLoadModule('/src/apis/system_api.js')
  const option = { key: 'ocr', params: { fields: [{ key: 'url' }] }, value: { url: 'before' } }
  const directory = {
    default_engine: 'rapid_ocr', option_keys: ['ocr'],
    engines: ['rapid_ocr', 'offline', 'disable'].map(engine_id => ({ engine_id }))
  }
  const errors = t.mock.method(message, 'error', () => {})
  const initial = Promise.withResolvers()
  const options = t.mock.method(ocrApi, 'getOptions', async () => directory)
  options.mock.mockImplementationOnce(() => initial.promise)
  const health = t.mock.method(ocrApi, 'getHealth', async () => ({
    health: { rapid_ocr: { status: 'configured' }, offline: { status: 'unhealthy' } }
  }))
  const config = t.mock.method(configOptionsApi, 'getOptions', async () => ({ options: [option, { key: 'other' }] }))
  const save = t.mock.method(configApi, 'updateConfigBatch', async value => value)
  const child = { ...Selector, setup(props, context) {
    selector = Selector.setup(props, context)
    return () => null
  } }
  // 挂载真实设置模板，验证选择器的目录、错误与选择事件都接到了配置表单。
  const source = new URL('../../src/modules/settings/ui/OCRSettingsSection.vue', import.meta.url)
  const { descriptor } = parse(await readFile(source, 'utf8'))
  const node = () => ({ children: [] })
  const renderer = createRenderer({
    createComment: node, createElement: node, createText: node,
    insert(child, parent, before) {
      child.parent = parent
      parent.children.splice(before ? parent.children.indexOf(before) : parent.children.length, 0, child)
    },
    remove(child) { child.parent.children.splice(child.parent.children.indexOf(child), 1) },
    nextSibling: child => child.parent.children[child.parent.children.indexOf(child) + 1],
    parentNode: child => child.parent,
    setText() {}, setElementText() {}, patchProp() {}
  })
  app = renderer.createApp({
    components: { OCRSelector: child },
    setup(props, context) {
      panel = Settings.setup(props, context)
      return { ...panel }
    },
    render: compile(descriptor.template.content)
  }).use(pinia)
  for (const tag of ['a-button', 'a-input', 'a-input-password', 'a-select', 'a-checkbox']) app.component(tag, () => null)
  app.provide(ssrContextKey, { modules: new Set() })
  app.mount(node())
  await setImmediate()
  assert.equal(options.mock.callCount(), 1)
  assert.equal(health.mock.callCount(), 0)
  selector.handleOpenChange(true)
  assert.equal(options.mock.callCount(), 1)
  assert.equal(health.mock.callCount(), 1)
  selector.handleOpenChange(false)
  initial.reject(new Error('directory unavailable'))
  await setImmediate()
  assert.equal(errors.mock.callCount(), 1)
  assert.deepEqual(panel.configOptions.value, [])
  selector.handleOpenChange(true)
  await setImmediate()
  assert.deepEqual(panel.configOptions.value.map(item => item.key), ['ocr'])
  assert.deepEqual(selector.activeEngines.value.map(item => item.engine_id), ['rapid_ocr'])
  assert.deepEqual(selector.unavailableEngines.value.map(item => item.engine_id), ['offline'])
  panel.startEditing(panel.configOptions.value[0])
  panel.draftValue.value.url = 'draft'
  selector.selectEngine('rapid_ocr')
  selector.handleOpenChange(true)
  await setImmediate()
  assert.equal(options.mock.callCount(), 3)
  assert.equal(health.mock.callCount(), 3)
  assert.equal(config.mock.callCount(), 1)
  assert.deepEqual(save.mock.calls[0].arguments[0], { default_ocr_engine: 'rapid_ocr' })
  assert.equal(panel.draftValue.value.url, 'draft')
})
