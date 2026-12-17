import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createRenderer, h, nextTick, reactive } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

/** 运行完整 SFC 和真实 API，只替换浏览器连接、RFB 及 HTTP 服务端。 */
async function mountBrowser(t) {
  const sockets = [],
    viewers = [],
    requests = []
  const user = reactive({ token: 'fixture-token' })
  const props = reactive({ active: true })
  class Socket extends EventTarget {
    constructor(url) {
      super()
      this.url = url
      this.readyState = 0
      this.sent = []
      sockets.push(this)
    }
    send(data) {
      this.sent.push(data)
    }
    close() {
      this.readyState = 3
    }
    set onmessage(handler) {
      if (this.message) this.removeEventListener('message', this.message)
      this.message = handler
      if (handler) this.addEventListener('message', handler)
    }
    emit(type, data) {
      if (type === 'open') this.readyState = 1
      const event = Object.assign(new Event(type), { data })
      this.dispatchEvent(event)
      if (type === 'open') this.onopen?.(event)
    }
  }
  class Viewer extends EventTarget {
    constructor(target, socket) {
      super()
      assert.ok(target, 'RFB 必须在已挂载目标中创建')
      assert.equal(socket.readyState, 1, 'RFB 只能接收已打开的 socket')
      this.socket = socket
      this.frames = []
      this.focusCount = 0
      this.disconnected = false
      socket.onmessage = (event) => this.frames.push(event.data)
      viewers.push(this)
    }
    focus() {
      this.focusCount++
    }
    disconnect() {
      this.disconnected = true
      this.socket.close()
    }
  }
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const body = options.body ? JSON.parse(options.body) : undefined
    requests.push({ url, body, options })
    return Response.json({ status: 'ready' })
  })
  const previousWindow = globalThis.window
  const previousSocket = globalThis.WebSocket
  globalThis.window = { location: { origin: 'https://yuxi.example' } }
  globalThis.WebSocket = Socket
  globalThis.__browserPanelTest = { Viewer }
  const server = await createTestServer({
    configFile: false,
    server: { middlewareMode: true },
    resolve: {
      alias: {
        '@/apis': fileURLToPath(new URL('../../src/apis', import.meta.url)),
        '@novnc/novnc': 'virtual:browser-rfb'
      }
    },
    plugins: [
      {
        name: 'browser-boundaries',
        enforce: 'pre',
        resolveId(id) {
          if (id.startsWith('virtual:browser-') || id === 'ant-design-vue') return '\0' + id
        },
        load(id) {
          if (id === '\0virtual:browser-rfb')
            return 'export default globalThis.__browserPanelTest.Viewer'
          if (id === '\0ant-design-vue') return 'export const message = { error() {} }'
          if (id === '\0virtual:browser-panel') {
            return compileScript(
              parse(
                readFileSync(
                  new URL('../../src/modules/sandbox/ui/SandboxBrowserViewer.vue', import.meta.url),
                  'utf8'
                )
              ).descriptor,
              {
                id: 'browser-panel-test',
                inlineTemplate: true
              }
            ).content
          }
        }
      }
    ]
  })
  let app
  t.after(async () => {
    app?.unmount()
    t.mock.timers.reset()
    await server.close()
    globalThis.window = previousWindow
    globalThis.WebSocket = previousSocket
    delete globalThis.__browserPanelTest
  })
  const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
  configureApiAuth({ getToken: () => user.token })
  const { default: Panel } = await server.ssrLoadModule('virtual:browser-panel')
  const node = (type) =>
    Object.assign(new EventTarget(), {
      type,
      children: [],
      props: {},
      parent: null,
      querySelector: () => null
    })
  const renderer = createRenderer({
    createElement: node,
    createText: (text) => ({ ...node('text'), text }),
    createComment: () => node('comment'),
    insert(child, parent, anchor) {
      if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
      child.parent = parent
      const index = anchor ? parent.children.indexOf(anchor) : -1
      if (index < 0) parent.children.push(child)
      else parent.children.splice(index, 0, child)
    },
    remove(child) {
      child.parent?.children.splice(child.parent.children.indexOf(child), 1)
    },
    setText: (node, text) => {
      node.text = text
    },
    setElementText: (node, text) => {
      node.text = text
      node.children = []
    },
    parentNode: (node) => node.parent,
    nextSibling: (node) => node.parent?.children[node.parent.children.indexOf(node) + 1],
    patchProp: (node, key, old, value) => {
      node.props[key] = value
    }
  })
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const windows = reactive([props])
  app = renderer.createApp({ render: () => windows.map((options) => h(Panel, options)) })
  app.component('a-button', {
    setup:
      (_, { attrs, slots }) =>
      () =>
        h('button', attrs, slots.default?.())
  })
  const host = node('root')
  app.mount(host)
  const settle = async () => {
    await setImmediate()
    await nextTick()
  }
  const text = (node) => (node.text || '') + node.children.map(text).join('')
  const find = (node, predicate) =>
    predicate(node) ? node : node.children.map((child) => find(child, predicate)).find(Boolean)
  const button = (label) =>
    find(
      host,
      (node) => node.type === 'button' && (node.props['aria-label'] || text(node).trim()) === label
    )
  const click = async (label) => {
    const target = button(label)
    assert.ok(target, `缺少按钮：${label}`)
    assert.ok(!target.props.disabled, `按钮不可用：${label}`)
    target.props.onClick()
    await settle()
  }
  async function ready({ connected = true, accepted = true } = {}) {
    const socket = sockets.at(-1)
    socket.emit('open')
    socket.emit(
      'message',
      JSON.stringify({
        identity: 'a'.repeat(64),
        input_enabled: Boolean(JSON.parse(socket.sent[0]).takeover)
      })
    )
    if (accepted) socket.emit('message', 'ready')
    if (connected) viewers.at(-1).dispatchEvent(new Event('connect'))
    await settle()
    return viewers.at(-1)
  }
  return {
    user,
    props,
    sockets,
    viewers,
    requests,
    ready,
    settle,
    click,
    async openWindow() {
      windows.push({ active: true })
      await settle()
      await ready()
      await click('操作浏览器')
      return ready()
    },
    canTakeover: () => button('操作浏览器')?.props.disabled === false,
    hasAction: () => Boolean(find(host, (node) => node.type === 'button')),
    tick: async (milliseconds) => {
      t.mock.timers.tick(milliseconds)
      await settle()
    }
  }
}

test('默认只读，接管与停止都重连，停止操作无需等只读连接成功', async (t) => {
  const view = await mountBrowser(t)
  const original = await view.ready()
  assert.equal(view.sockets[0].url, 'wss://yuxi.example/api/user/sandbox/browser/view')
  assert.deepEqual(JSON.parse(original.socket.sent[0]), { token: 'fixture-token' })
  assert.equal(original.socket.sent.length, 1)
  assert.equal(original.viewOnly, true)
  const frame = new Uint8Array([82, 70, 66]).buffer
  original.socket.emit('message', frame)
  assert.deepEqual(original.frames, [frame])
  await view.click('操作浏览器')
  assert.equal(original.disconnected, true)
  const control = await view.ready()
  assert.equal(JSON.parse(control.socket.sent[0]).takeover, 'a'.repeat(64))
  assert.equal(control.viewOnly, false)
  assert.equal(control.focusCount, 1)
  await view.click('停止操作')
  assert.equal(control.disconnected, true)
  assert.equal(control.viewOnly, true)
  assert.equal((await view.ready()).viewOnly, true)
  assert.deepEqual(view.requests, [])
})

test('noVNC 先连上时，必须等来宾完成窗口交接才允许接管', async (t) => {
  const view = await mountBrowser(t)
  const candidate = await view.ready({ accepted: false })
  assert.equal(view.canTakeover(), false)
  candidate.socket.emit('message', 'ready')
  await view.settle()
  assert.equal(view.canTakeover(), true)
  await view.click('操作浏览器')
  const control = await view.ready()
  assert.equal(control.viewOnly, false)
})

test('直接打开不支持 Cube 的独立页面时停止连接，不提供启动或重连操作', async (t) => {
  const view = await mountBrowser(t)
  view.sockets[0].emit('message', JSON.stringify({ error: { code: 'browser_view_requires_cube' } }))
  await view.settle()
  assert.equal(view.sockets[0].readyState, 3)
  assert.equal(view.hasAction(), false)
  assert.equal(view.requests.length, 0)
})

test('网关就绪但未完成 RFB 握手时超时断开，重新连接后正常观看', async (t) => {
  const view = await mountBrowser(t)
  const stale = await view.ready({ connected: false })
  await view.tick(35000)
  assert.equal(stale.disconnected, true)
  assert.equal(view.sockets[0].readyState, 3)
  await view.click('重新连接')
  const fresh = await view.ready()
  await view.tick(35000)
  assert.equal(fresh.disconnected, false)
  assert.equal(fresh.viewOnly, true)
})

test('浏览器尚未启动时等待用户确认，空闲断开不新建连接，手动重连默认只读', async (t) => {
  const view = await mountBrowser(t)
  view.sockets[0].emit('open')
  view.sockets[0].emit('message', JSON.stringify({ error: { code: 'browser_view_not_ready' } }))
  await view.settle()
  assert.equal(view.requests.length, 0)
  await view.click('连接浏览器')
  assert.equal(view.requests[0].url, '/api/user/sandbox/browser/start')
  await view.ready()
  await view.click('操作浏览器')
  const control = await view.ready()
  // 后台窗口尚未处理断线，新窗口已完成接管。
  const other = await view.openWindow()
  const opened = view.sockets.length
  control.socket.emit('close')
  await view.settle()
  assert.equal(control.disconnected, true)
  assert.equal(view.sockets.length, opened)
  assert.equal(other.viewOnly, false)
  assert.equal(other.socket.readyState, 1)
  await view.click('重新连接')
  assert.equal((await view.ready()).viewOnly, true)
})

test('隐藏后关闭连接，迟到的接管确认不能启用新连接，身份变化后断开', async (t) => {
  const view = await mountBrowser(t)
  await view.ready()
  await view.click('操作浏览器')
  const pending = await view.ready({ connected: false })
  view.props.active = false
  await view.settle()
  assert.equal(pending.disconnected, true)
  view.props.active = true
  await view.settle()
  await view.click('重新连接')
  const fresh = await view.ready()
  pending.dispatchEvent(new Event('connect'))
  assert.equal(fresh.viewOnly, true)
  view.user.token = ''
  assert.equal(fresh.disconnected, true)
})

test('另一实例的接管确认不会启用输入，手动重连恢复只读', async (t) => {
  const view = await mountBrowser(t)
  await view.ready()
  await view.click('操作浏览器')
  const socket = view.sockets.at(-1)
  socket.emit('open')
  socket.emit('message', JSON.stringify({ identity: 'b'.repeat(64), input_enabled: true }))
  await view.settle()
  assert.equal(socket.readyState, 3)
  await view.click('重新连接')
  assert.equal((await view.ready()).viewOnly, true)
})
