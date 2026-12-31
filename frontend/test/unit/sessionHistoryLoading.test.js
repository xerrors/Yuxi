import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { nextTick, reactive, toRef } from 'vue'
import { mountThreadTimeline } from '../helpers/threadTimeline.js'

test('首屏补齐身份不打断读取，同账号重新登录才释放旧状态并重订一次', async (t) => {
  const loads = []
  const { state, runtime } = await mountThreadTimeline(t, undefined, {
    runtime: { loadThread: async id => { loads.push(id); return true } }
  })
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ id: 1, username: 'reader', uid: 'reader', role: 'user' })
  )
  const opened = runtime.peekThreadState('thread')
  opened.pendingInputId = 'first'
  await state.user.getCurrentUser()
  assert.equal(runtime.peekThreadState('thread').pendingInputId, 'first')
  assert.deepEqual(loads, ['thread'])
  state.user.applySession({ user_id: 1, access_token: 'test-reader', role: 'user' })
  assert.equal(runtime.peekThreadState('thread').pendingInputId, null)
  assert.deepEqual(loads, ['thread', 'thread'])
})

test('页面保留相同会话地址时，换账号后仍能读取新账号的历史', async (t) => {
  const { state, runtime } = await mountThreadTimeline(t)
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (url.includes('/items?')) {
      return Response.json({
        data: [{ id: 'item', type: 'message', role: 'user', status: 'completed',
          content: [{ type: 'input_text', text: '本次登录的历史' }], yuxi: {} }],
        yuxi: { runs: [] }, has_more: false
      })
    }
    return Response.json({ id: 'thread', yuxi: {} })
  })
  state.user.logout()
  state.user.applySession({ user_id: 'another', access_token: 'another', role: 'user' })
  await runtime.refreshThreadHistory('thread')
  assert.equal(runtime.threadMessages.thread?.[0]?.content, '本次登录的历史')
})

test('来源提取复用当前目录，消息更新和撤权立即生效', async (t) => {
  let reads = 0
  const knowledgeBases = reactive([{ get name() { reads++; return '资料库' } }])
  const { state } = await mountThreadTimeline(t)
  state.agentStore.availableKnowledgeBases = knowledgeBases
  const hit = { content: '初稿' }
  const calls = [
    { name: '资料库', tool_call_result: { content: [hit] } },
    { name: 'web_search', tool_call_result: { content: { results: [{ title: '网页', url: 'https://example.org' }] } } }
  ]
  const group = { messages: [{ type: 'ai', tool_calls: calls }] }
  const sources = state.getMessageGroupSources
  assert.equal(sources(group).knowledgeChunks[0].content, '初稿')
  hit.content = '定稿'
  assert.equal(sources(group).knowledgeChunks[0].content, '定稿')
  assert.equal(sources({ messages: [{ type: 'ai', turn_id: 'turn', tool_calls: calls }] }).webSources.length, 1)
  assert.equal(reads, 1)
  knowledgeBases.pop()
  assert.deepEqual(sources(group).knowledgeChunks, [])
  assert.equal(sources(group).webSources.length, 1)
})

/** 用真实页面状态与可观察消息位置验证历史追加。 */
async function setup(t, fetch) {
  let anchorPosition = 120
  const container = {
    addEventListener() {}, removeEventListener() {},
    scrollTop: 800,
    scrollHeight: 4000,
    getBoundingClientRect: () => ({ top: 0 }),
    querySelectorAll: () => [anchor]
  }
  const anchor = {
    isConnected: true,
    dataset: { historyKey: 'message-1' },
    getBoundingClientRect: () => ({
      top: anchorPosition - container.scrollTop,
      bottom: anchorPosition - container.scrollTop + 1000
    })
  }
  const { state, props } = await mountThreadTimeline(t, fetch)
  state.chatMainRef.value = container
  state.historyPages.value.thread = { hasMore: true, loading: false }
  for (const method of ['disableAutoScroll', 'cancelPendingScrolls', 'handleScroll']) {
    t.mock.method(state.scrollController, method, () => {})
  }
  return {
    ...state,
    workspaceActive: toRef(props, 'active'),
    currentChatId: toRef(props, 'threadId'),
    pageVisible: toRef(props, 'pageVisible'),
    isLoadingMessages: toRef(props, 'loading'),
    container,
    prepend(height) {
      anchorPosition += height
      container.scrollHeight += height
    }
  }
}

test('贴底时展开长提问保留阅读起点，收起后按钮不跳动也不触发历史加载', async (t) => {
  let reads = 0
  const { state } = await mountThreadTimeline(t, async () => { reads++ })
  const container = {
    scrollTop: 300,
    scrollHeight: 1100,
    clientHeight: 800,
    contains: (element) => element === button,
    scrollTo({ top }) { this.scrollTop = top }
  }
  const button = {
    getBoundingClientRect: () => ({ top: container.scrollHeight - container.scrollTop - 200 })
  }
  state.chatMainRef.value = container
  state.historyPages.value.thread = { hasMore: true }
  const expand = state.handleUserMessageToggle({ button, expanded: true })
  container.scrollHeight += 1200
  await expand
  state.scrollController.handleResize()
  assert.equal(container.scrollTop, 300)
  assert.equal(state.scrollController.shouldAutoScroll, false)

  container.scrollTop = 1500
  state.handleWorkspaceScroll()
  const before = button.getBoundingClientRect().top
  const collapse = state.handleUserMessageToggle({ button, expanded: false })
  container.scrollHeight -= 1200
  await collapse
  state.handleWorkspaceScroll()
  assert.equal(button.getBoundingClientRect().top, before)
  assert.equal(state.scrollController.shouldAutoScroll, true)
  assert.equal(reads, 0)
})

test('向上接近顶部自动加载，向下或远离顶部不加载', async (t) => {
  let reads = 0
  const h = await setup(t, async () => {
    reads++
  })
  h.handleWorkspaceScroll()
  h.container.scrollTop = 700
  h.handleWorkspaceScroll()
  h.container.scrollTop = 750
  h.handleWorkspaceScroll()
  assert.equal(reads, 0)
  h.container.scrollTop = 590
  h.handleWorkspaceScroll()
  await nextTick()
  assert.equal(reads, 1)
})

test('追加保持可见消息位置，保留请求期间的用户滚动且锁定重复加载', async (t) => {
  let finish,
    reads = 0
  const h = await setup(t, () => {
    reads++
    return new Promise((resolve) => {
      finish = resolve
    })
  })
  const loading = h.loadEarlierMessages()
  await h.loadEarlierMessages()
  assert.equal(reads, 1)
  h.container.scrollTop = 650
  h.prepend(1600)
  finish()
  await loading
  assert.equal(h.container.scrollTop, 2250, '1600px 追加高度 + 请求期间 650px 阅读位置')
  assert.equal(h.earlierMessagesLoading.value, false)
})

for (const blocked of [
  'workspaceActive',
  'pageVisible',
  'isLoadingMessages',
  'hasMore',
  'loading'
]) {
  test(`${blocked} 不满足读取条件时不请求历史`, async (t) => {
    let reads = 0
    const h = await setup(t, async () => {
      reads++
    })
    if (blocked === 'hasMore') h.historyPages.value.thread.hasMore = false
    else if (blocked === 'loading') h.historyPages.value.thread.loading = true
    else h[blocked].value = blocked === 'isLoadingMessages'
    h.handleWorkspaceScroll()
    h.container.scrollTop = 0
    h.handleWorkspaceScroll()
    await h.loadEarlierMessages()
    assert.equal(reads, 0)
  })
}

test('失败停止自动重试，手动重试恢复且保持滚动位置', async (t) => {
  let reads = 0
  const h = await setup(t, async () => {
    if (++reads === 1) throw new Error('offline')
    h.prepend(500)
  })
  await h.loadEarlierMessages()
  assert.equal(h.earlierMessagesError.value, true)
  assert.equal(h.container.scrollTop, 800)
  h.handleWorkspaceScroll()
  h.container.scrollTop = 300
  h.handleWorkspaceScroll()
  assert.equal(reads, 1)
  await h.loadEarlierMessages()
  assert.equal(h.earlierMessagesError.value, false)
  assert.equal(h.container.scrollTop, 800)
})

for (const changed of ['thread', 'container', 'visibility']) {
  test(`请求期间改变 ${changed} 不移动新视图`, async (t) => {
    let finish
    const h = await setup(t,
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    const loading = h.loadEarlierMessages()
    h.prepend(1600)
    if (changed === 'thread') h.currentChatId.value = 'other'
    if (changed === 'container') h.chatMainRef.value = { addEventListener() {}, removeEventListener() {} }
    if (changed === 'visibility') h.workspaceActive.value = false
    await nextTick()
    const settledTop = h.container.scrollTop
    finish()
    await loading
    assert.equal(h.container.scrollTop, settledTop)
  })
}

test('同一 Run 内追加旧消息或 continuation 重挂载时，以同 key 的可见消息锚定', async (t) => {
  let finish
  const h = await setup(t, () => new Promise(resolve => { finish = resolve }))
  const loading = h.loadEarlierMessages()
  h.prepend(1000)
  const oldAnchor = h.container.querySelectorAll()[0]
  oldAnchor.isConnected = false
  const newAnchor = { ...oldAnchor, isConnected: true }
  h.container.querySelectorAll = selector => {
    assert.equal(selector, '.history-display-item', '消息组顶部不能表示组内阅读位置')
    return [newAnchor]
  }
  finish()
  await loading
  assert.equal(h.container.scrollTop, 1800)
})


test('A → B → A 后旧分页完成不能移动新视口或解除新请求的 loading', async (t) => {
  const pending = []
  const h = await setup(t, () => new Promise(resolve => pending.push(resolve)))
  const old = h.loadEarlierMessages()
  h.currentChatId.value = 'other'
  h.currentChatId.value = 'thread'
  await nextTick()
  h.historyPages.value.thread = { hasMore: true, loading: false }
  h.container.scrollTop = 300
  const current = h.loadEarlierMessages()
  pending[0]()
  await old
  assert.equal(h.earlierMessagesLoading.value, true)
  assert.equal(h.container.scrollTop, 300)
  pending[1]()
  await current
  assert.equal(h.earlierMessagesLoading.value, false)
})


test('scroll 事件尚未派发时快速隐藏再显示仍恢复真实 DOM 位置', async (t) => {
  const h = await setup(t, async () => {})
  await nextTick()
  h.container.scrollTop = 450
  h.handleWorkspaceScroll()
  h.container.scrollTop = 700
  h.workspaceActive.value = false
  // 模拟隐藏布局失去滚动范围，但没有收到最后的 scroll 事件。
  h.container.scrollTop = 0
  h.workspaceActive.value = true
  await nextTick()
  assert.equal(h.container.scrollTop, 700)
})

test('自动读取与 refresh 共享一次历史读取，通知后不等待输入准备', async (t) => {
  const history = Promise.withResolvers()
  const input = Promise.withResolvers()
  const reads = [], notifications = []
  const { state } = await mountThreadTimeline(t, undefined, {
    runtime: { loadThread: (threadId) => { reads.push(threadId); return history.promise } },
    props: { onLoaded: ({ threadId }) => { notifications.push(threadId); return input.promise } }
  })
  const refresh = state.load(true)
  assert.deepEqual(reads, ['thread'])
  assert.deepEqual(notifications, [])

  let readResult
  void refresh.then((result) => { readResult = result }).catch(() => {})
  history.resolve(true)
  await setImmediate()
  try {
    assert.deepEqual(notifications, ['thread'])
    assert.equal(readResult, true, '监听器尚在准备输入时，历史读取已完成')
  } finally {
    input.resolve(false)
  }
  assert.equal(await refresh, true)
})

test('历史读取失败仍由 refresh 返回，且不通知宿主准备输入', async (t) => {
  const history = Promise.withResolvers()
  const notifications = []
  const { state } = await mountThreadTimeline(t, undefined, {
    runtime: { loadThread: () => history.promise },
    props: { onLoaded: ({ threadId }) => { notifications.push(threadId) } }
  })
  const error = Object.assign(new Error('history unavailable'), { status: 503 })
  const failed = assert.rejects(state.load(true), error)
  history.reject(error)
  await failed

  assert.deepEqual(notifications, [])
})
