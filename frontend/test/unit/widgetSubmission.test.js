import assert from 'node:assert/strict'
import test, { before, after, afterEach } from 'node:test'
import { createRenderer, h, reactive, ssrContextKey } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'
import { mountSessionWorkspace } from '../helpers/sessionWorkspace.js'

let server
let rendererComponent
let nodeComponent
const apps = []
const hostNode = () => ({ children: [], parent: null })
const renderer = createRenderer({
  createElement: hostNode,
  createText: hostNode,
  createComment: hostNode,
  insert(child, parent) {
    child.parent = parent
    parent.children.push(child)
  },
  remove(child) {
    const i = child.parent?.children.indexOf(child) ?? -1
    if (i >= 0) child.parent.children.splice(i, 1)
  },
  setText() {},
  setElementText() {},
  parentNode: (n) => n.parent,
  nextSibling: () => null,
  patchProp() {}
})
before(async () => {
  server = await createTestServer({
    server: { middlewareMode: true, hmr: false },
    ssr: { noExternal: ['ant-design-vue'] },
    plugins: [
      {
        name: 'widget-modal-boundary',
        enforce: 'pre',
        resolveId(id) {
          if (id === 'ant-design-vue') return '\0widget-ant'
        },
        load(id) {
          if (id === '\0widget-ant') return 'export const Modal = {}'
        }
      }
    ]
  })
  rendererComponent = (await server.ssrLoadModule('/src/shared/ui/WidgetRenderer.vue')).default
  nodeComponent = (await server.ssrLoadModule('/src/shared/ui/WidgetNode.vue')).default
})
after(async () => {
  await server.close()
})
afterEach(() => {
  for (const app of apps.splice(0)) app.unmount()
})

/** 挂载完整组件，以真实响应式状态驱动动作。 */
function setupComponent(component, props, emit = () => {}) {
  let state
  const app = renderer.createApp({
    setup() {
      state = component.setup(props, { expose() {}, emit })
      return () => h('div')
    }
  })
  app.provide(ssrContextKey, { modules: new Set() })
  app.mount(hostNode())
  apps.push(app)
  return state
}

/** 装配真实会话，隔离发送网络边界。 */
async function setupSender(t) {
  const sent = []
  const { state, agentStore, runtime } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread',
    stubChildren: true,
    send: async (thread, draft, options) => {
      sent.push({ thread, draft, options })
      return true
    }
  })
  t.mock.method(agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  await state.refreshSessionAgent('thread', 'agent')
  state.userInput.value = '尚未发送的草稿'
  state.draftFilesByThread.value.thread = [{ id: 'attachment' }]
  return { ...state, sent, agentStore, runtime }
}

test('点击按钮发送标签文本，草稿与附件保留给普通发送', async (t) => {
  const view = await setupSender(t)
  const widget = setupFeedback(view.handleWidgetAction, '<Button>  比较 A &amp; B  </Button>')
  let pending
  const draw = setupComponent(nodeComponent, { node: widget.parsed.value.node }, (_, action) => {
    pending = widget.handleAction(action)
  })
  const button = draw()
  assert.deepEqual(view.sent, [])
  button.props.onClick()
  await pending
  assert.equal(widget.submitted.value, true)
  assert.equal(view.sent.length, 1)
  assert.equal(view.sent[0].draft.text, '比较 A & B')
  assert.deepEqual(view.sent[0].draft.attachments, [])
  assert.deepEqual(view.sent[0].draft.images, [])
  assert.equal(view.userInput.value, '尚未发送的草稿')
  assert.deepEqual(view.currentPendingThreadAttachments.value, [{ id: 'attachment' }])
  view.sendCooldownActive.value = false
  await view.handleSendMessage()
  assert.equal(view.sent[1].draft.text, '尚未发送的草稿')
  assert.deepEqual(view.sent[1].draft.attachments, [{ id: 'attachment' }])
})

test('等待回答、接收失败和发送禁用时按钮不创建输入', async (t) => {
  const view = await setupSender(t)
  for (const text of [undefined, null, 1, '   ']) {
    assert.equal(await view.handleWidgetAction({ type: 'send_message', text }), false)
  }
  assert.equal(view.userInput.value, '尚未发送的草稿')
  const threadState = view.getThreadState('thread')
  for (const setBlocked of [
    (blocked) => {
      threadState.turnStatus = blocked ? 'requires_action' : null
    },
    (blocked) => {
      threadState.readingLoading = blocked
    },
    (blocked) => {
      view.sendCooldownActive.value = blocked
    }
  ]) {
    setBlocked(true)
    assert.equal(view.widgetActionsDisabled.value, true)
    assert.equal(await view.handleWidgetAction({ type: 'send_message', text: '继续' }), false)
    setBlocked(false)
  }
  view.pendingSends.value.thread = { text: '上一次回答' }
  assert.equal(view.widgetActionsDisabled.value, true)
  assert.equal(await view.handleWidgetAction({ type: 'send_message', text: '继续' }), false)
  assert.deepEqual(view.sent, [])
})

/** 反馈只以会话的接收结果为准，拒绝和超时可以由会话继续处理。 */
function setupFeedback(handler, source = '<Button>继续</Button>') {
  const props = reactive({ source, closed: true, disabled: false, actionHandler: handler })
  const state = setupComponent(rendererComponent, props)
  return { ...state, props }
}

const followUp = { type: 'send_message', text: '继续' }

test('禁用时不发送，双击和同块其他追问不能重复发送', async () => {
  const { promise, resolve } = Promise.withResolvers()
  const messages = []
  const widget = setupFeedback(({ text }) => {
    messages.push(text)
    return promise
  })
  widget.props.disabled = true
  await widget.handleAction(followUp)
  assert.deepEqual(messages, [])
  widget.props.disabled = false
  const pending = widget.handleAction(followUp)
  assert.equal(widget.submitting.value, true)
  assert.equal(widget.submitted.value, false)
  await widget.handleAction(followUp)
  resolve(true)
  await pending
  await widget.handleAction({ type: 'send_message', text: '换个方案' })
  assert.equal(widget.submitted.value, true)
  assert.deepEqual(messages, ['继续'])
})

test('接收失败后允许重试，成功后清除错误', async () => {
  const widget = setupFeedback(async () => false)
  await widget.handleAction(followUp)
  assert.equal(widget.failed.value, true)
  assert.equal(widget.submitted.value, false)
  widget.props.actionHandler = async () => true
  await widget.handleAction(followUp)
  assert.equal(widget.submitted.value, true)
  assert.equal(widget.failed.value, false)
})

test('会话重试接收同一输入后，原按钮从失败变为已提交', async () => {
  let submission
  const widget = setupFeedback(async (action) => {
    submission = action
    return false
  })
  await widget.handleAction(followUp)
  assert.equal(widget.failed.value, true)
  submission.onAccepted()
  assert.equal(widget.submitted.value, true)
  assert.equal(widget.failed.value, false)
})

test('智能体不可用时，历史 widget 和直接发送均不创建输入', async (t) => {
  const view = await setupSender(t)
  t.mock.method(view.agentStore, 'fetchAgentDetail', async () => ({ can_run: false }))
  await view.refreshSessionAgent('thread', 'agent')
  assert.equal(view.widgetActionsDisabled.value, true)
  assert.equal(await view.handleWidgetAction(followUp), false)
  assert.equal(await view.handleSendMessage(), false)
  assert.deepEqual(view.sent, [])
})
