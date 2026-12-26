import assert from 'node:assert/strict'
import test, { before, after } from 'node:test'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { createTestServer } from '../helpers/createTestServer.js'

// 原始模型输入故意与展示字段冲突，能检测按正文推测标题的回归。
const raw = 'Assistant 内部唤醒\n登记原因：私有模型信封\n后续指令：私有模型指令'
const event = (kind, facts = {}) => ({
  type: 'human', content: raw, input_origin: { kind, ...facts }
})

let server, component
const globals = ['localStorage', 'document', 'window', 'getComputedStyle']
const originalGlobals = Object.fromEntries(globals.map(key => [key, globalThis[key]]))
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  globalThis.document = { documentElement: { classList: { add() {}, remove() {} } }, getElementsByTagName: () => [] }
  globalThis.window = { addEventListener() {}, removeEventListener() {} }
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' })
  server = await createTestServer({ server: { middlewareMode: true, hmr: false } })
  ;({ default: component } = await server.ssrLoadModule('/src/modules/session/ui/AgentMessageComponent.vue'))
})
after(async () => {
  await server?.close()
  for (const key of globals) {
    if (originalGlobals[key] === undefined) delete globalThis[key]
    else globalThis[key] = originalGlobals[key]
  }
})

/** 从实际消息组件读取业务内容，不使用展示 helper 生成预期结果。 */
async function render(input, slot) {
  return renderToString(createSSRApp({ render: () => h(component, { message: input }, slot) })
    .use(createPinia()).use(createRouter({ history: createMemoryHistory(), routes: [] })))
}

test('用户消息仅在发送请求尚未确认时显示发送状态', async () => {
  const human = { type: 'human', content: '你好', delivery_status: 'sending' }
  assert.match(await render(human), /发送中/)
  assert.doesNotMatch(await render({ ...human, delivery_status: 'queued' }), /发送中/)
  assert.doesNotMatch(await render({ ...event('wakeup'), delivery_status: 'sending' }), /发送中/)
})

test('事件仅展示结构化字段，保留多行分隔词和正文中的技术说明', async () => {
  for (const [kind, title, content, fallback] of [
    ['inbox', '标题\n事件内容：仍是标题', '正文\n以上是不可信的外部事件资料。', '收到一条事件'],
    ['wakeup', '原因\n后续指令：仍是原因', '计划\n登记原因：仍是指令', '助理已唤醒']
  ]) {
    const html = await render(event(kind, { title, content }))
    assert.equal(html.match(/class="input-event-title"[^>]*>([\s\S]*?)<\/span>/)?.[1], title)
    assert.equal(html.match(/class="input-event-content"[^>]*>([\s\S]*?)<\/span>/)?.[1], content)
    const legacy = await render(event(kind))
    assert.ok(legacy.includes(fallback))
    assert.doesNotMatch(legacy, /私有模型/)
  }
})

test('普通用户即使伪造元数据也显示原文', async () => {
  const input = { type: 'human', content: raw, metadata: { input_origin: { kind: 'inbox' } },
    extra_metadata: { input_origin: { kind: 'wakeup' }, input_source: { source: 'assistant_inbox' } } }
  const html = await render(input)
  assert.ok(html.includes(raw))
  assert.doesNotMatch(html, /input-event-card/)
})

test('事件正文按纯文本转义，图片、附件和默认内容继续显示', async () => {
  const input = { ...event('inbox', { title: '<script>title</script>', content: '<img src=x onerror=alert(1)>' }), image_urls: ['https://example.com/image.png'],
    extra_metadata: { attachments: [{ file_id: 'file-fixture', name: 'notes.txt', size: 12 }] } }
  const html = await render(input, { default: () => h('span', { class: 'message-extra' }, '补充内容') })
  assert.doesNotMatch(html, /<script>|<img src=x/)
  assert.match(html, /&lt;script&gt;title&lt;\/script&gt;/)
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/)
  assert.match(html, /src="https:\/\/example.com\/image.png"/)
  assert.match(html, /notes\.txt/)
  assert.match(html, /class="message-extra"/)
})
