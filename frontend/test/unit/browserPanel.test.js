import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createRenderer, h, nextTick, reactive } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

/** 运行完整 SFC 和真实 API，只替换浏览器连接、RFB 及 HTTP 服务端。 */
async function mountBrowser(t, { mode = 'agent', context = 'personal', customApi = false, withViewerApi = true, active = true, websocket = true, needsConnection = false } = {}) {
  const sockets = [], viewers = [], requests = []
  const user = reactive({ token: 'fixture-token', userId: 'user-a' })
  const props = reactive({ active, context, contextKey: 'thread-a' })
  class Socket extends EventTarget {
    constructor(url) { super(); this.url = url; this.readyState = 0; this.sent = []; sockets.push(this) }
    send(data) { this.sent.push(data) }
    close() { this.readyState = 3 }
    emit(type, data) {
      if (type === 'open') this.readyState = 1
      this[`on${type}`]?.({ data })
      this.dispatchEvent(new Event(type))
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
      socket.onmessage = event => this.frames.push(event.data)
      viewers.push(this)
    }
    focus() { this.focusCount++ }
    disconnect() { this.disconnected = true; this.socket.close() }
  }
  let reply = payload => ({ ...payload, mode })
  let browserReply = () => ({ status: 'ready' })
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const body = options.body ? JSON.parse(options.body) : undefined
    requests.push({ url, body, options })
    const data = url.endsWith('/control') ? await reply(body) : await browserReply(options)
    return data instanceof Response ? data : Response.json(data)
  })
  const previousWindow = globalThis.window
  const previousSocket = globalThis.WebSocket
  globalThis.window = { location: { origin: 'https://yuxi.example' } }
  globalThis.WebSocket = websocket ? Socket : undefined
  globalThis.__browserPanelTest = { user, Viewer }
  const server = await createTestServer({
    configFile: false,
    server: { middlewareMode: true },
    resolve: { alias: {
      '@/apis': fileURLToPath(new URL('../../src/apis', import.meta.url)),
      '@/modules/identity': 'virtual:browser-user',
      '@novnc/novnc/lib/rfb': 'virtual:browser-rfb'
    } },
    plugins: [{
      name: 'browser-boundaries',
      enforce: 'pre',
      resolveId(id) {
        if (id.startsWith('virtual:browser-') || id === 'ant-design-vue') return '\0' + id
      },
      load(id) {
        if (id === '\0virtual:browser-user') return 'export const useUserStore = () => globalThis.__browserPanelTest.user'
        if (id === '\0virtual:browser-rfb') return 'export default globalThis.__browserPanelTest.Viewer'
        if (id === '\0ant-design-vue') return 'export const message = { error() {} }'
        if (id === '\0virtual:browser-panel') {
          return compileScript(parse(readFileSync(new URL('../../src/modules/session/ui/BrowserPanel.vue', import.meta.url), 'utf8')).descriptor, {
            id: 'browser-panel-test', inlineTemplate: true
          }).content
        }
      }
    }]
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
  const { personalBrowserApi, createBrowserTakeoverApi } = await server.ssrLoadModule('/src/apis/devices_api.js')
  if (context === 'takeover') {
    if (withViewerApi) props.viewerApi = createBrowserTakeoverApi('turn-a', 'wait-a', () => 'a'.repeat(64))
  } else {
    props.viewerApi = customApi ? { ...personalBrowserApi } : personalBrowserApi
  }
  const { default: Panel } = await server.ssrLoadModule('virtual:browser-panel')
  const node = type => ({ type, children: [], props: {}, parent: null })
  const renderer = createRenderer({
    createElement: node,
    createText: text => ({ ...node('text'), text }),
    createComment: () => node('comment'),
    insert(child, parent, anchor) {
      if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
      child.parent = parent
      const index = anchor ? parent.children.indexOf(anchor) : -1
      if (index < 0) parent.children.push(child)
      else parent.children.splice(index, 0, child)
    },
    remove(child) { child.parent?.children.splice(child.parent.children.indexOf(child), 1) },
    setText: (node, text) => { node.text = text },
    setElementText: (node, text) => { node.text = text; node.children = [] },
    parentNode: node => node.parent,
    nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1],
    patchProp: (node, key, old, value) => { node.props[key] = value }
  })
  t.mock.timers.enable({ apis: ['setTimeout'] })
  app = renderer.createApp({ render: () => h(Panel, props) })
  app.component('a-button', { setup: (_, { attrs, slots }) => () => h('button', attrs, slots.default?.()) })
  const host = node('root')
  app.mount(host)
  const settle = async () => { await setImmediate(); await nextTick() }
  const text = node => (node.text || '') + node.children.map(text).join('')
  const find = (node, predicate) => predicate(node) ? node : node.children.map(child => find(child, predicate)).find(Boolean)
  const button = label => find(host, node => node.type === 'button' && (node.props['aria-label'] || text(node).trim()) === label)
  const click = async label => {
    const target = button(label)
    assert.ok(target, `缺少按钮：${label}`)
    assert.ok(!target.props.disabled, `按钮不可用：${label}`)
    target.props.onClick()
    await settle()
  }
  const ready = (readyMode = mode) => {
    const socket = sockets.at(-1)
    socket.emit('open')
    socket.emit('message', JSON.stringify({ instance_id: 'instance-a', connection_id: `connection-${sockets.length}`, mode: readyMode }))
    viewers.at(-1).dispatchEvent(new Event('connect'))
    return viewers.at(-1)
  }
  const failHandshake = async (error) => {
    sockets.at(-1).emit('open')
    sockets.at(-1).emit('message', JSON.stringify({ error }))
    await settle()
  }
  if (needsConnection) {
    await failHandshake({ code: 'browser_view_not_ready', message: '请先连接本人的沙盒浏览器' })
  }
  return {
    personalBrowserApi, user, props, sockets, viewers, requests, ready, failHandshake, settle, click, button,
    hasAlert: () => Boolean(find(host, node => node.props.role === 'alert')),
    setReply: fn => { reply = fn },
    setBrowserReply: fn => { browserReply = fn },
    unmount: () => app.unmount(),
    tick: async (milliseconds = 2000) => { t.mock.timers.tick(milliseconds); await settle() }
  }
}

test('只读时等待 Cube 允许键鼠，停止操作时立即只读', async t => {
  const view = await mountBrowser(t)
  assert.equal(view.requests.length, 0, '打开面板不自动创建浏览器')
  assert.equal(view.viewers.length, 0, 'ready 前不创建 RFB')
  assert.equal(view.button('操作浏览器').props.disabled, true)
  const rfb = view.ready()
  await view.settle()
  assert.equal(view.button('操作浏览器').props.disabled, false)
  assert.equal(view.sockets[0].url, 'wss://yuxi.example/api/devices/cube-browser/view')
  assert.deepEqual(view.sockets[0].sent.map(JSON.parse), [{ token: 'fixture-token' }])
  assert.equal(rfb.viewOnly, true)
  assert.equal(rfb.focusOnClick, false)
  assert.equal(rfb.scaleViewport, true)
  assert.equal(rfb.resizeSession, false)
  assert.equal(rfb.clipViewport, false)
  assert.equal(rfb.background, 'var(--gray-25)')
  const frame = new Uint8Array([82, 70, 66]).buffer
  view.sockets[0].emit('message', frame)
  assert.deepEqual(rfb.frames, [frame], 'JSON ready 后二进制帧直接交给 RFB')

  const pending = Promise.withResolvers()
  view.setReply(() => pending.promise)
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, true)
  assert.equal(rfb.focusCount, 0)
  await view.tick()
  assert.equal(view.requests.length, 1, '接管 HTTP 进行中不发送 status')
  pending.resolve({ instance_id: 'instance-a', connection_id: 'connection-1', mode: 'human' })
  await view.settle()
  view.setReply(payload => ({ ...payload, mode: 'human' }))
  assert.equal(rfb.viewOnly, false)
  assert.equal(rfb.focusCount, 1)
  await view.tick(5000)
  assert.equal(rfb.focusCount, 1, '普通轮询不抢焦点')
  const release = Promise.withResolvers()
  view.setReply(() => release.promise)
  await view.click('停止操作')
  assert.equal(rfb.viewOnly, true, 'release 发送前关闭输入')
  release.resolve({ instance_id: 'instance-a', connection_id: 'connection-1', mode: 'agent' })
  await view.settle()
  assert.equal(rfb.viewOnly, true)
  assert.deepEqual(view.requests.map(item => item.body.action), ['takeover', 'status', 'release'])
  for (const request of view.requests) {
    assert.equal(request.url, '/api/devices/cube-browser/control')
    assert.equal(request.options.headers.Authorization, 'Bearer fixture-token')
    assert.equal(request.body.instance_id, 'instance-a')
    assert.equal(request.body.connection_id, 'connection-1')
  }
})

test('接管失败与状态查询失败都撤销本地输入，迟到 human 不会自动恢复', async t => {
  const view = await mountBrowser(t)
  const rfb = view.ready()
  await view.settle()
  view.setReply(() => { throw new Error('控制请求失败') })
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, true)
  assert.equal(view.hasAlert(), true)
  view.setReply(payload => ({ ...payload, mode: 'human' }))
  await view.tick(5000)
  assert.equal(rfb.viewOnly, true)
  assert.equal(rfb.focusCount, 0)
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, false)
  view.setReply(() => { throw new Error('状态失联') })
  await view.tick(5000)
  assert.equal(rfb.viewOnly, true)
  view.setReply(payload => ({ ...payload, mode: 'human' }))
  await view.tick(5000)
  assert.equal(rfb.viewOnly, true)
})

test('重连默认只读，隐藏面板关闭当前连接', async t => {
  const view = await mountBrowser(t, { mode: 'human' })
  const rfb = view.ready()
  await view.settle()
  await view.tick()
  assert.equal(rfb.viewOnly, true)
  const pending = Promise.withResolvers()
  view.setReply(() => pending.promise)
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, true)
  assert.equal(view.button('操作浏览器').props.disabled, true)
  pending.resolve({ instance_id: 'instance-a', connection_id: 'connection-1', mode: 'human' })
  await view.settle()
  assert.equal(rfb.viewOnly, false)
  await view.click('断开观看')
  assert.equal(rfb.disconnected, true)
  assert.equal(rfb.viewOnly, true)
  const count = view.requests.length
  await view.tick()
  assert.equal(view.requests.length, count)
  await view.click('重新连接')
  const next = view.ready()
  await view.settle()
  assert.equal(next.viewOnly, true)
  assert.equal(next.focusCount, 0)
  view.props.active = false
  await view.settle()
  assert.equal(next.disconnected, true)
  view.props.active = true
  await view.settle()
  await view.tick()
  assert.equal(view.sockets.length, 2, '重新显示不悄悄旋转租约')
  assert.equal(view.requests.some(item => item.body.action === 'release'), false)
})

test('切换 Thread、账号与卸载撤销连接，旧响应和旧 RFB 回调不能恢复输入', async t => {
  const view = await mountBrowser(t)
  const rfb = view.ready()
  await view.settle()
  const pending = Promise.withResolvers()
  view.setReply(() => pending.promise)
  await view.click('操作浏览器')
  view.props.contextKey = 'thread-b'
  await view.settle()
  assert.equal(rfb.disconnected, true)
  assert.equal(view.requests[0].options.signal.aborted, true)
  await view.click('重新连接')
  const next = view.ready()
  await view.settle()
  pending.resolve({ instance_id: 'instance-a', connection_id: 'connection-1', mode: 'human' })
  rfb.dispatchEvent(new Event('disconnect'))
  await view.settle()
  assert.equal(next.viewOnly, true)
  assert.equal(next.disconnected, false)
  assert.equal(next.focusCount, 0)
  view.user.token = 'other-token'
  view.user.userId = 'user-b'
  assert.equal(next.disconnected, true, '账号变化同步关闭输入')
  await view.settle()
  await view.click('重新连接')
  const last = view.ready()
  await view.settle()
  assert.deepEqual(last.socket.sent.map(JSON.parse), [{ token: 'other-token' }])
  view.unmount()
  assert.equal(last.disconnected, true)
  assert.equal(view.requests.some(item => item.body.action === 'release'), false)
})

test('握手错误、超时及未知模式可恢复，只有连接浏览器按钮触发创建', async t => {
  const view = await mountBrowser(t)
  view.sockets[0].emit('open')
  view.sockets[0].emit('message', JSON.stringify({ error: '当前部署不支持浏览器画面' }))
  await view.settle()
  assert.equal(view.hasAlert(), true)
  assert.equal(view.sockets[0].readyState, 3)
  assert.equal(view.viewers.length, 0)
  assert.equal(view.requests.length, 0)
  await view.click('重新连接')
  view.sockets[1].emit('message', JSON.stringify({ instance_id: 'i', connection_id: 'c', mode: 'unknown' }))
  await view.settle()
  assert.equal(view.hasAlert(), true)
  assert.equal(view.sockets[1].readyState, 3)
  assert.equal(view.viewers.length, 0)
  await view.click('重新连接')
  t.mock.timers.tick(15000)
  await view.settle()
  assert.equal(view.hasAlert(), true)
  assert.equal(view.sockets[2].readyState, 3)
  assert.equal(view.button('连接浏览器'), undefined, '超时只能重试观看')
  await view.click('重新连接')
  await view.failHandshake({ code: 'browser_view_not_ready', message: '请先连接本人的沙盒浏览器' })
  assert.equal(view.button('重新连接'), undefined)
  assert.equal(view.requests.length, 0, '未就绪时仍要用户明确连接')
  await view.click('连接浏览器')
  assert.equal(view.requests.length, 1)
  assert.equal(view.requests[0].url, '/api/devices/cube-browser')
  assert.deepEqual(view.requests[0].body, {})
  assert.equal(view.sockets.length, 5)
  await view.failHandshake({ code: 'sandbox_busy', message: '环境正在操作，请重试' })
  assert.equal(view.button('连接浏览器'), undefined, '启动完成后画面忙只重试观看')
  await view.click('重新连接')
  assert.equal(view.requests.length, 1, '重试观看不重复提交启动请求')
})

test('环境忙时只重试观看，恢复后保持只读', async t => {
  const view = await mountBrowser(t, { mode: 'human' })
  await view.failHandshake({ status: 409, code: 'sandbox_busy', message: '环境正在操作，请重试' })
  assert.equal(view.hasAlert(), true)
  assert.equal(view.button('连接浏览器'), undefined)
  await view.click('重新连接')
  assert.equal(view.requests.length, 0, '重试观看不得创建或唤醒环境')
  assert.equal(view.ready().viewOnly, true)
})

test('普通 status 与用户控制串行，错租约或未知控制模式不能开放输入', async t => {
  const view = await mountBrowser(t)
  const rfb = view.ready()
  await view.settle()
  const pending = Promise.withResolvers()
  view.setReply(() => pending.promise)
  await view.tick(5000)
  assert.equal(view.button('操作浏览器').props.disabled, true)
  await view.tick(5000)
  assert.equal(view.requests.length, 1)
  pending.resolve({ instance_id: 'instance-a', connection_id: 'connection-1', mode: 'agent' })
  await view.settle()
  view.setReply(() => ({ instance_id: 'instance-a', connection_id: 'wrong', mode: 'human' }))
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, true)
  assert.equal(view.hasAlert(), true)
  view.setReply(payload => ({ ...payload, mode: 'unexpected' }))
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, true)
  assert.equal(view.hasAlert(), true)
})

test('显式启动只调用 Cube，ready 前不开新的观看连接', async t => {
  const view = await mountBrowser(t, { needsConnection: true })
  const pending = Promise.withResolvers()
  view.setBrowserReply(() => pending.promise)
  await view.click('连接浏览器')
  assert.equal(view.sockets.length, 1)
  assert.equal(view.button('操作浏览器').props.disabled, true)
  pending.resolve({ status: 'ready' })
  await view.settle()
  assert.equal(view.sockets.length, 2)
  assert.deepEqual(view.requests.map(item => [item.options.method, item.url]), [['POST', '/api/devices/cube-browser']])
  assert.equal(view.ready().viewOnly, true)
})

test('切换账号会取消正在等待的 Cube 启动', async t => {
  const view = await mountBrowser(t, { needsConnection: true })
  const pending = Promise.withResolvers()
  view.setBrowserReply(() => pending.promise)
  await view.click('连接浏览器')
  const signal = view.requests[0].options.signal
  view.user.token = 'other-token'
  assert.equal(signal.aborted, true)
  pending.resolve({ status: 'ready' })
  await view.settle()
  assert.equal(view.sockets.length, 1)
})

test('Cube 启动超时后可以重试，旧响应无法建立观看连接', async t => {
  const view = await mountBrowser(t, { needsConnection: true })
  const pending = Promise.withResolvers()
  view.setBrowserReply(() => pending.promise)
  await view.click('连接浏览器')
  await view.tick(60000)
  assert.equal(view.hasAlert(), true)
  assert.ok(view.button('连接浏览器'))
  assert.equal(view.requests[0].options.signal.aborted, true)
  pending.resolve({ status: 'ready' })
  await view.settle()
  assert.equal(view.sockets.length, 1)
})

for (const error of [
  { status: 409, code: 'browser_view_upgrade_required', message: '运行环境需要升级浏览器查看组件' },
  { status: 503, code: 'browser_view_unavailable' }
]) {
  test(`WS 握手失败后关闭连接并允许重新观看：${error.code}`, async t => {
    const view = await mountBrowser(t)
    await view.failHandshake(error)
    assert.equal(view.hasAlert(), true)
    assert.equal(view.sockets[0].readyState, 3)
    assert.equal(view.viewers.length, 0)
    await view.tick(15000)
    assert.equal(view.hasAlert(), true)
    assert.equal(view.sockets.length, 1)
    await view.click('重新连接')
    assert.equal(view.sockets.length, 2)
    assert.equal(view.requests.length, 0)
    assert.equal(view.ready().viewOnly, true)
    await view.settle()
    assert.equal(view.hasAlert(), false)
  })
}

test('显式 personal 即使注入 viewer 接口也允许启动并监听身份', async t => {
  const view = await mountBrowser(t, { customApi: true, needsConnection: true })
  await view.click('连接浏览器')
  assert.equal(view.requests[0].url, '/api/devices/cube-browser')
  const rfb = view.ready()
  await view.settle()
  view.user.token = 'new-personal-token'
  assert.equal(rfb.disconnected, true)
})

test('显式 takeover 不受个人身份影响且未就绪时不允许创建环境', async t => {
  const view = await mountBrowser(t, { context: 'takeover' })
  view.user.token = null
  const rfb = view.ready()
  await view.settle()
  assert.deepEqual(view.sockets[0].sent.map(JSON.parse), [{ token: 'a'.repeat(64) }])
  view.user.userId = 'another-user'
  assert.equal(rfb.disconnected, false)
  view.setReply(payload => ({ ...payload, mode: 'human' }))
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, false)
  assert.equal(view.requests[0].options.headers.Authorization, `Bearer ${'a'.repeat(64)}`)
  await view.click('断开观看')
  await view.click('重新连接')
  await view.failHandshake({ code: 'browser_view_not_ready', message: '尚未就绪' })
  assert.equal(view.button('连接浏览器'), undefined)
  await view.click('重新连接')
  assert.equal(view.requests.some(request => request.url.endsWith('/cube-browser')), false)
})

test('takeover 未提供观看接口时不会回退到个人浏览器', async t => {
  const view = await mountBrowser(t, { context: 'takeover', withViewerApi: false })
  await view.settle()
  assert.equal(view.sockets.length, 0)
  assert.equal(view.button('连接浏览器'), undefined)
  await view.click('重新连接')
  assert.equal(view.sockets.length, 0)
  assert.equal(view.requests.length, 0)
})

test('交还请求在面板卸载后继续，旧响应不会恢复输入', async t => {
  const view = await mountBrowser(t, { context: 'takeover', mode: 'human' })
  const rfb = view.ready()
  await view.settle()
  const response = Promise.withResolvers()
  view.setReply(() => response.promise)
  await view.click('交还给智能体')
  view.unmount()
  assert.equal(view.requests[0].options.signal, undefined)
  response.resolve({ instance_id: 'instance-a', connection_id: 'connection-1', mode: 'agent' })
  await view.settle()
  assert.equal(rfb.viewOnly, true)
  assert.equal(rfb.disconnected, true)
})

test('长时间没有键鼠操作时自动交还输入门', async t => {
  const view = await mountBrowser(t)
  const rfb = view.ready()
  await view.settle()
  view.setReply(payload => ({ ...payload, mode: 'human' }))
  await view.click('操作浏览器')
  assert.equal(rfb.viewOnly, false)
  await view.tick(80000)
  assert.equal(view.requests.some(item => item.body.action === 'release'), false, '轮询不能重置空闲计时')
  await view.tick(20000)
  assert.equal(view.requests.at(-1).body.action, 'release')
  assert.equal(rfb.viewOnly, true)
})

test('观看断开后仍可按最后租约交还', async t => {
  const view = await mountBrowser(t, { context: 'takeover', mode: 'human' })
  const rfb = view.ready()
  await view.settle()
  rfb.dispatchEvent(new Event('disconnect'))
  await view.settle()
  assert.ok(view.button('交还给智能体'), '断开后仍保留交还入口')
  await view.click('交还给智能体')
  assert.deepEqual(view.requests.at(-1).body, {
    instance_id: 'instance-a', connection_id: 'connection-1', action: 'release'
  })
  assert.equal(view.button('交还给智能体'), undefined)
})

test('不支持 WebSocket 时不提供连接操作且不发送请求', async t => {
  const view = await mountBrowser(t, { websocket: false })
  assert.equal(view.button('重新连接'), undefined)
  assert.equal(view.button('连接浏览器'), undefined)
  assert.equal(view.sockets.length, 0)
  assert.equal(view.requests.length, 0)
})
