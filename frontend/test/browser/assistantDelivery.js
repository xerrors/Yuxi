// 使用确定性 HTTP 数据验证助理主对话的跨渠道消息和私聊状态回读。
async page => {
  const check = (condition, reason) => { if (!condition) throw new Error(reason) }
  const origin = page.url().split('/').slice(0, 3).join('/')
  const agent = {
    agent_id: 'delivery-agent', name: '交付测试', can_run: true, is_default: true, is_assistant: true,
    config_json: { context: {} }, configurable_items: {}, metadata: {}
  }
  const assistant = { id: 'delivery-assistant', agent_id: agent.agent_id, thread_id: 'delivery-thread', name: '小析' }
  const at = '2026-12-24T16:30:00Z'
  let deliveryReads = 0
  const submitted = []
  const web = []
  const deliveryStatus = { source: 'background', target: 'feishu', status: 'queued' }
  const dialogue = [
    [1, 'user', '先在网页确认', { source: 'web' }],
    [2, 'assistant', '已在网页确认。', { source: 'web', target: 'web', status: 'sent' }],
    [3, 'user', '请发到飞书', { source: 'feishu' }],
    [4, 'assistant', '今天有一项待确认的安排。', deliveryStatus],
    [5, 'assistant', '之前的提醒。', { source: 'web', target: 'feishu', status: 'failed', error: '请重新配对' }]
  ].map(([id, role, text, delivery]) => ({
    id: 'record-' + id, cursor: 'message:' + id, type: 'message', role, source_message_id: id, source_index: 0, delivery,
    turn_id: 'turn-' + id, run_id: 'run-' + id, created_at: at,
    content: [{ type: role === 'user' ? 'input_text' : 'output_text', text }]
  })).reverse()
  const conversation = '/api/assistant/conversation/' + assistant.thread_id
  const privateMessage = (id, text, status, time) => ({
    id: 'inbox:' + id, cursor: 'inbox:' + id, type: 'message', role: 'user', inbox_id: id,
    status, delivery: { source: 'feishu' }, created_at: time, received_at: time, source_index: 0,
    refresh: status === 'received', content: [{ type: 'input_text', text }]
  })
  const letter = privateMessage('private-letter', '收到一条合成私聊消息。', 'received', at)
  const archivedLetter = privateMessage('archived-letter', '这是一条更早的合成私聊消息。', 'unbound', '2026-12-23T16:30:00Z')

  await page.addInitScript(() => {
    if (location.protocol.startsWith('http')) localStorage.setItem('user_token', 'delivery-browser-fixture')
  })
  await page.route(/\/api\//, async route => {
    const request = route.request()
    const path = request.url().split('?')[0].replace(origin, '')
    const method = request.method()
    let json = { data: [], files: [], attachments: [], skills: [], projects: [], entries: [], config: {} }
    if (path.endsWith('/system/info')) json = { success: true, data: { branding: { name: '语析', logo: '/favicon.svg' } } }
    if (path.endsWith('/discovery')) json = { capabilities: { features: { assistant: true } } }
    if (path.endsWith('/auth/me')) json = { id: 'delivery-user', uid: 'delivery-user', username: '交付测试', role: 'superadmin' }
    if (path.endsWith('/check-first-run')) json = { first_run: false }
    if (path === '/api/user/config') json = { enable_memory: true }
    if (path === '/api/agent') json = { agents: [agent] }
    if (path === '/api/agent/' + agent.agent_id) json = agent
    if (path === '/api/projects') json = []
    if (path === '/api/assistant') json = { assistant, model_available: true, model_error: '' }
    if (path === '/api/assistant/activity') json = { activity: [] }
    if (path === '/api/assistant/sessions' || path.endsWith('/cooperation')) json = { sessions: [] }
    if (path.endsWith('/delivery-thread') || path.endsWith('/viewed')) json = {
      id: assistant.thread_id, object: 'agent.session', status: 'completed', agent: { id: agent.agent_id },
      metadata: {}, yuxi: { title: '交付测试', context: {}, config: {}, current_turn: null }
    }
    if (path === conversation) {
      const params = new URL(request.url()).searchParams
      const incremental = params.get('order') === 'asc'
      const cursor = params.get('after')
      const ids = params.getAll('refresh_ids')
      if (ids.includes('message:4')) {
        check(deliveryStatus.status !== 'sent', '重复查询已完成的消息')
        deliveryStatus.status = ++deliveryReads === 1 ? 'retrying' : 'sent'
      }
      const current = dialogue.map(item => ({ ...item, refresh: ['queued', 'retrying'].includes(item.delivery.status) }))
      current.push(letter)
      const data = incremental
        ? web.slice(web.findIndex(item => item.cursor === cursor) + 1)
        : cursor ? [archivedLetter] : [...web].reverse().concat(current)
      json = {
        data, first_id: data[0]?.cursor || null, last_id: data.at(-1)?.cursor || null,
        has_more: !incremental && !cursor, yuxi: { runs: [], refreshed: current.filter(item => ids.includes(item.cursor)) }
      }
    }
    if (path.endsWith('/events') && method === 'POST') {
      check(path === '/api/v1/agents/me/assistant/sessions/delivery-thread/events', '提交未使用本人助理接口')
      const event = request.postDataJSON().events[0]
      check(!Object.hasOwn(event.yuxi, 'web_only'), '提交包含已废弃的渠道限制')
      const key = request.headers()['idempotency-key']
      const id = submitted.length + 7
      const input_id = 'web-submission-' + id
      const release = Promise.withResolvers()
      const message = {
        id: 'record-' + id, cursor: 'message:' + id, type: 'message', role: 'user', input_id,
        source_message_id: id, turn_id: 'turn-' + id, run_id: 'run-' + id, created_at: new Date().toISOString(),
        content: event.input[0].content
      }
      submitted.push({ key, message, release })
      await release.promise
      return route.fulfill({ status: 202, json: { input_id, status: 'accepted' } })
    }
    if (path.endsWith('/receipt')) {
      const key = new URL(request.url()).searchParams.get('idempotency_key')
      const item = submitted.find(entry => entry.key === key)
      return route.fulfill(item ? { json: { input_id: item.message.input_id, status: 'accepted' } } : { status: 404, json: {} })
    }
    if (path.includes('/inputs/web-submission-')) {
      const { input_id, run_id, turn_id } = submitted.find(entry => path.endsWith('/' + entry.message.input_id)).message
      json = { input_id, run_id, turn_id, status: 'consumed', items: [] }
    }
    if (path.endsWith('/queue')) json = { inputs: [], status: 'ready', queue_paused: false }
    return route.fulfill({ json })
  })

  const read = (suffix, method = 'GET', matches = () => true) => page.waitForResponse(async response =>
    response.url().split('?')[0].endsWith(suffix) && response.request().method() === method && matches(await response.json())
  )
  await page.goto(origin + '/assistant')
  const bubble = page.getByText(letter.content[0].text, { exact: true })
  const older = page.getByText(archivedLetter.content[0].text, { exact: true })
  await bubble.waitFor()
  check(await older.count() === 0, '初次读取带回了历史来信')
  await page.getByRole('button', { name: '加载更早消息', exact: true }).click()
  await older.waitFor()
  for (const change of [
    { status: 'queued', input_id: 'private-input' },
    { status: 'consumed', source_message_id: 6, turn_id: 'turn-6', run_id: 'run-6', refresh: false }
  ]) {
    const updated = read(conversation, 'GET', value => value.yuxi.refreshed.some(item => item.status === change.status))
    Object.assign(letter, change)
    await updated
    await bubble.waitFor()
  }
  await page.reload()
  await bubble.waitFor()
  await page.getByText('今天有一项待确认的安排。', { exact: true }).waitFor()
  check(deliveryReads === 2, '待发送状态应回读到重试和最终结果，刷新后不再查询')

  const textbox = page.getByRole('textbox', { name: /向助理发送消息/ })
  // 两次有意提交同一句。首次先回执，第二次让正式消息越过尚未返回的 POST。
  const text = '请核对今天的事项'
  const questions = page.getByText(text, { exact: true })
  const statuses = page.getByRole('status')
  const idle = await statuses.count()
  const paint = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  for (const delayed of [false, true]) {
    const index = submitted.length
    await textbox.fill(text)
    const submittedEvent = page.waitForRequest(req => req.method() === 'POST' && req.url().endsWith('/events'))
    const response = read('/events', 'POST')
    await page.getByRole('button', { name: '发送消息', exact: true }).click()
    await submittedEvent
    const node = await questions.nth(index).elementHandle()
    const { message, release } = submitted[index]
    const checkBubble = async () => {
      await paint()
      check(await questions.count() === index + 1, '同一次提交出现重复气泡，或两次同文提交被误合并')
      check(await questions.nth(index).evaluate((el, initial) => el === initial, node), '正式消息没有原位接管发送中的气泡')
    }
    try {
      check(await statuses.count() === idle + 1, '发送时应只有一个进度提示')
      const shown = read(conversation, 'GET', value => value.data.some(item => item.input_id === message.input_id))
      const consumed = read('/inputs/' + message.input_id)
      if (!delayed) {
        release.resolve()
        await consumed
      }
      web.push(message)
      await Promise.all([shown, consumed])
      await checkBubble()
      release.resolve()
      check((await response).status() === 202, '提交没有被接收')
      await checkBubble()
    } finally {
      release.resolve()
    }
  }
  check(submitted.length === 2 && submitted[0].key !== submitted[1].key, '同文提交需要独立的接收身份')
  return { deliveryReads, submissions: submitted.length }
}
