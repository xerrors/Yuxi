// 固定公开协议数据验证真实页面重排；不调用模型或写入业务记录。
// playwright-cli -s=reading-ui run-code --filename=frontend/test/browser/chatReadingPosition.js
// prettier-ignore
async page => {
  await page.unrouteAll({ behavior: 'wait' })
  const check = (ok, message) => { if (!ok) throw new Error(message) }
  const origin = page.url().split('/').slice(0, 3).join('/')
  const agentReady = Promise.withResolvers()
  const coldState = Promise.withResolvers()
  const assistantQueue = Promise.withResolvers()
  let delayState = false
  const agent = { agent_id: 'reading-agent', name: '阅读测试智能体', can_run: true, is_default: true, config_json: { context: { model: 'fixture:chat' } }, configurable_items: {}, metadata: {} }
  const thread = { id: 'reading-thread', object: 'agent.session', status: 'completed', agent: { id: agent.agent_id }, metadata: {}, created_at: 1793400000, yuxi: { title: '对话阅读位置验证', context: {}, config: {}, current_turn: null, project_id: null } }
  const items = Array.from({ length: 24 }, (_, i) => ({
    id: `reading-message-${i}`, object: 'agent.session.item', type: 'message', role: 'user', status: 'completed', turn_id: `reading-turn-${i}`,
    content: [{ type: 'input_text', text: `阅读段落 ${i + 1}：` + '宽度改变后，正在阅读的这行文字应该留在视窗内。我们用长段落验证自动换行，不依赖固定像素或滚动百分比。'.repeat(55) }],
    yuxi: { message_id: `reading-message-${i}`, run_id: `reading-run-${i}`, created_at: new Date(1793400000000 + i * 1000).toISOString() }
  }))
  const runs = items.map((item, i) => ({ id: item.yuxi.run_id, turn_id: item.turn_id, status: 'completed', artifacts: [], created_at: new Date(1793400000000 + i * 1000).toISOString() }))
  const conversation = items.map((item, index) => ({
    id: item.id, cursor: 'message:' + (index + 1), type: 'message', role: item.role, content: item.content,
    source_message_id: index + 1, source_index: 0, run_id: item.yuxi.run_id,
    turn_id: item.turn_id, created_at: item.yuxi.created_at
  }))
  conversation.at(-1).content = [{ type: 'input_text', text: items.at(-1).content[0].text + ' @work:"inbox:letter-id 历史收件引用"' }]
  const letter = {
    inbox_id: 'letter-id', source: 'assistant_mail', sender: { uid: 'lin01', username: '小林' },
    title: '核对会议安排', content: '请确认明天下午的时间。署名：其他用户', received_at: '2026-12-01T01:00:00Z'
  }
  const sentMail = {
    inbox_id: 'sent-letter', source: 'assistant_mail', recipient: letter.sender, direction: 'sent',
    title: '改期确认', content: '下午三点见。', received_at: '2026-12-01T01:15:00Z', mail_count: 3
  }
  const earlierMail = { ...letter, inbox_id: 'first-letter', title: '第一封通知', content: '请先预留下午的时间。' }
  const card = { id: 'inbox:letter-id', cursor: 'inbox:letter-id', inbox_id: letter.inbox_id, type: letter.source,
    sender: letter.sender, title: letter.title, excerpt: letter.content, created_at: letter.received_at }
  const sourceUrl = 'https://github.com/xerrors/Yuxi/pull/27#issuecomment-42'
  let overviewReads = 0
  let sentInputs = 0
  let assistant = false
  let traceReads = 0
  let failNavigation = false
  await page.route('https://api.github.com/**', route => route.fulfill({ json: {} }))
  await page.route('**/api/**', async route => {
    const path = route.request().url().split('?')[0].replace(origin, '')
    if (route.request().method() === 'POST' && path.endsWith('/events')) {
      sentInputs++
      return route.fulfill({ json: { input_id: 'reference-input', status: 'accepted' } })
    }
    let json = { data: [], files: [], attachments: [], skills: [], projects: [], providers: [], config: {} }
    if (path.endsWith('/system/info')) json = { success: true, data: { branding: { name: '语析', logo: '/favicon.svg' } } }
    if (path.endsWith('/discovery')) json = { capabilities: { features: { assistant: true, knowledge: false } } }
    if (path.endsWith('/auth/me')) json = { id: 'reading-user', uid: 'reading-user', username: '阅读测试', role: 'superadmin' }
    if (path.endsWith('/check-first-run')) json = { first_run: false }
    if (path === '/api/user/config') json = { enable_memory: true }
    if (path === '/api/agent' || path === '/api/agent/reading-agent') await agentReady.promise
    if (path === '/api/agent') json = { agents: [agent] }
    if (path === '/api/mention/resources') json = {}
    if (path === '/api/agent/reading-agent') json = { ...agent, is_assistant: assistant }
    if (path === '/api/projects') json = []
    if (path === '/api/mention/sessions') json = [{ thread_id: 'other-thread', title: '普通对话标题' }]
    if (path === '/api/assistant') json = { assistant: { id: 'reading-assistant', agent_id: agent.agent_id, thread_id: thread.id, name: '小析', can_manage: true, icon: '/icons/assistant/orbit.svg' }, model_available: true }
    if (path === '/api/devices') json = { state: 'ready', devices: [
      { id: 'other', kind: 'browser', name: '沙盒浏览器', status: 'online' },
      { id: 'sandbox', kind: 'browser', name: '沙盒浏览器', status: 'offline' }
    ] }
    if (path === '/api/devices/sandbox-browser') json = { status: 'authorized', device_id: 'sandbox' }
    if (path === '/api/assistant/workboard') json = {
      tasks: [{ id: 'venue', title: '核对会议安排', status: 'todo', owner: 'user', resources: [], timeline: [] }],
      activity: [], timezone: 'Asia/Shanghai'
    }
    if (path === '/api/assistant/activity' || path === '/api/assistant/inbox') overviewReads++
    if (path === '/api/assistant/activity') {
      json = { activity: [4, 3, 2, 1].map(day => ({
        id: String(day), line: day, title: '动态记录' + day, kind: 'task', at: '2026-12-0' + day + 'T10:00:00Z'
      })) }
    }
    if (path === '/api/assistant/sessions') json = { sessions: [
      { session_id: 'completed-task', title: '核对上周的发布记录', turn_status: 'completed' },
      { session_id: 'reading-task-1', title: '整理本周研究笔记', turn_status: 'running' }
    ] }
    if (path === '/api/assistant/inbox') {
      const params = new URL(route.request().url()).searchParams
      const selected = params.get('inbox_id')
      const events = params.get('folder') === 'sent' ? [sentMail] : [{
        inbox_id: 'pr-comment', source: 'github', source_url: sourceUrl, title: 'PR #27 有一条讨论',
        content: '补充了兼容性说明，可在原评论核对。', received_at: '2026-12-01T02:00:00Z'
      }, letter]
      json = { events: selected ? events.filter(event => event.inbox_id === selected) : events }
      if (selected === letter.inbox_id) json.correspondence = params.has('cursor')
        ? { events: [earlierMail] }
        : { events: [sentMail], next_cursor: sentMail.inbox_id }
      if (selected === sentMail.inbox_id) json.correspondence = { events: [letter, earlierMail] }
    }
    if (path === '/api/v1/agents/sessions') json = { data: assistant ? [] : [thread], has_more: false }
    if (path.endsWith('/reading-thread') || path.endsWith('/viewed')) json = thread
    if (path === '/api/agent/threads/reading-thread/navigation') {
      if (failNavigation) return route.fulfill({ status: 503, json: { detail: '暂时无法核对会话' } })
      json = { session_id: thread.id, name: thread.yuxi.title, tree_root_session_id: thread.id, parent_session_id: null, is_assistant_main: assistant }
    }
    if (path.endsWith('/items')) {
      traceReads++
      json = { data: items, has_more: false, yuxi: { runs } }
    }
    if (path === '/api/assistant/conversation/reading-thread') {
      const data = route.request().url().includes('order=asc') ? [] : [card, ...conversation.toReversed()]
      json = { object: 'list', data, has_more: false,
        first_id: data[0]?.cursor, last_id: data.at(-1)?.cursor, yuxi: { runs, refreshed: [] } }
    }
    if (path.endsWith('/model-metrics')) json = { models: { 'fixture:chat': { average_ttft_ms: 118, ttft_samples: 3, output_tokens_per_second: 39, tps_samples: 3 } } }
    if (path.endsWith('/state')) {
      if (delayState) await coldState.promise
      json = { agent_state: {
        token_usage: {
          llm_input_tokens: 1200,
          thread: { total: { total_tokens: 1500 }, models: { 'fixture:chat': {
            model: { configured_model_spec: 'fixture:chat' }, model_call_count: 3,
            usage: { input_tokens: 1200, output_tokens: 300 },
            cache_observed_call_count: 3, cache_observed_input_tokens: 1200,
            cache_read_input_tokens: 600, uncached_input_tokens: 600, cache_hit_ratio: 0.5
          } } }
        },
        warnings: [{ code: 'reading-warning', message: '布局测试警告\n'.repeat(65) }]
      }, interrupt: null }
    }
    if (path.endsWith('/queue')) {
      if (assistant) await assistantQueue.promise
      json = { inputs: [], status: 'completed', queue_paused: false }
    }
    if (path.endsWith('/cooperation')) json = { sessions: [], members: [], edges: [] }
    if (path.endsWith('/feedback')) json = { items: [] }
    if (path.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: ': heartbeat\n\n' })
    return route.fulfill({ json })
  })
  await page.addInitScript(() => {
    if (!['http:', 'https:'].includes(location.protocol)) return
    localStorage.setItem('user_token', 'reading-fixture')
    localStorage.setItem('theme', 'light')
    localStorage.setItem('chat-ui-store', JSON.stringify({ sidebarCollapsed: false }))
  })
  try {
    await page.setViewportSize({ width: 1440, height: 960 })
    await page.goto(origin + '/agent/reading-thread')
    let chat = page.locator('.chat-main').filter({ visible: true })
    try {
      await chat.locator('.history-display-item').nth(12).waitFor()
    } finally {
      agentReady.resolve()
    }
    await chat.locator('[contenteditable="true"]').waitFor()
    check(await chat.getByText('本会话沿用创建时的智能体配置', { exact: false }).count() === 0, '历史先于智能体详情返回时误报配置修改')
    const usage = chat.getByRole('button', { name: '上下文使用情况' })
    const status = page.getByRole('button', { name: '状态', exact: true })
    const usageCard = page.locator('.side-panel--state.is-visible .token-usage-context-card')
    const cardFocused = () => page.waitForFunction(() => document.activeElement?.classList.contains('token-usage-context-card'))
    const statsVisible = () => usageCard.evaluate(card => {
      const pane = card.closest('.state-panel-body')
      const cardBounds = card.getBoundingClientRect()
      const paneBounds = pane.getBoundingClientRect()
      return pane.scrollTop > 0 && cardBounds.top >= paneBounds.top - 1 && cardBounds.bottom <= paneBounds.bottom + 1
    })
    await status.click()
    await usage.dispatchEvent('pointerdown', { bubbles: true, composed: true, pointerType: 'mouse' })
    await usage.press('Enter')
    await cardFocused()
    check(await statsVisible(), '用量入口未将用量卡片滚动到面板可见范围')
    await status.click()
    delayState = true
    await page.reload()
    try {
      await usage.click()
      await cardFocused()
      if (await usageCard.getAttribute('aria-expanded') === 'false') await usageCard.press('Enter')
      await page.locator('.side-panel--state.is-visible .token-usage-model-stats').getByText('39.0', { exact: true }).waitFor()
      check(!await page.getByText('警告', { exact: true }).isVisible(), '冷状态在验证指标前就已返回')
      coldState.resolve()
      await page.getByText('警告', { exact: true }).waitFor()
      check(await statsVisible(), '异步状态填充后用量卡片离开可见范围')
      await status.click()
    } finally {
      coldState.resolve()
    }
    await page.setViewportSize({ width: 1440, height: 960 })
    await page.waitForTimeout(400) // 等待首次历史定位和布局过渡结束。
    /** 使用独立字符作为 oracle，记录同一文字重排前后的视窗坐标。 */
    const placeAnchor = async () => {
      await chat.evaluate(el => {
        const message = el.querySelectorAll('.history-display-item')[12]
        const walker = document.createTreeWalker(message, NodeFilter.SHOW_TEXT)
        let node
        while ((node = walker.nextNode()) && node.length < 1800) { /* 找长段落正文 */ }
        if (!node) throw new Error('缺少长段落测试文本')
        const range = document.createRange()
        range.setStart(node, 1700)
        range.setEnd(node, 1701)
        el.scrollTop += range.getBoundingClientRect().top - el.getBoundingClientRect().top - 5
        window.__readingOracle = range
      })
      await page.waitForTimeout(120)
      return readAnchor()
    }
    const readAnchor = () => chat.evaluate(el => window.__readingOracle.getBoundingClientRect().top - el.getBoundingClientRect().top)
    const assertAnchor = async (top, label) => {
      await page.waitForTimeout(400) // 宽度过渡期间每帧均重新布局，检查最终坐标。
      const next = await readAnchor()
      check(Math.abs(next - top) <= 26, `${label}：同一字符偏移 ${next - top}px`)
    }
    const top = await placeAnchor()
    for (const width of [1024, 1440]) {
      await page.setViewportSize({ width, height: 960 })
      await assertAnchor(top, `视口 ${width}`)
    }
    await page.getByRole('button', { name: '折叠侧边栏', exact: true }).click()
    await assertAnchor(top, '收起主导航')
    await page.getByRole('button', { name: '展开侧边栏', exact: true }).click()
    await assertAnchor(top, '展开主导航')
    await page.getByRole('button', { name: '打开侧边栏', exact: true }).click()
    await assertAnchor(top, '打开右侧面板')
    await page.getByRole('button', { name: '隐藏侧边栏', exact: true }).click()
    await assertAnchor(top, '关闭右侧面板')
    await chat.evaluate(el => { el.scrollTop = el.scrollHeight })
    await page.waitForTimeout(150)
    for (const width of [1024, 1440]) {
      await page.setViewportSize({ width, height: 800 })
      await page.waitForTimeout(400)
      const gap = await chat.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
      check(gap <= 2, `底部跟随失效：${gap}px`)
    }
    const userTop = await placeAnchor()
    await page.setViewportSize({ width: 1024, height: 960 })
    await assertAnchor(userTop, '手动上滚后保持阅读')
    check(await chat.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight > 1000), '重排把用户拉回底部')
    await page.getByRole('button', { name: '折叠侧边栏', exact: true }).click()
    for (const label of ['对话', '助理', '个人空间']) {
      const link = page.getByRole('link', { name: label, exact: true })
      check(await link.getAttribute('aria-label') === label, '折叠导航缺少稳定名称：' + label)
      check(await link.locator('svg[aria-hidden="true"]').count() > 0, '装饰导航图标未隐藏：' + label)
    }
    await page.getByRole('button', { name: '展开侧边栏', exact: true }).click()
    assistant = true
    await page.goto(origin + '/assistant')
    chat = page.locator('.assistant-chat-main')
    await chat.locator('.history-display-item').last().waitFor()
    const initialGap = await chat.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
    check(initialGap <= 2, `队列仍在加载时助理首屏未定位到最新消息，距底部 ${initialGap}px`)
    const beforeQueue = await placeAnchor()
    const viewed = page.waitForResponse(response => response.url().endsWith('/reading-thread/viewed'))
    assistantQueue.resolve()
    await viewed
    await assertAnchor(beforeQueue, '助理队列加载完成后保持手动阅读位置')

    const beforeDirect = traceReads
    failNavigation = true
    await page.goto(origin + '/agent/reading-thread')
    const retry = page.getByRole('alert').getByRole('button')
    await retry.waitFor()
    failNavigation = false
    await retry.click()
    await page.getByRole('button', { name: '历史收件引用' }).click()
    const detail = page.getByRole('article', { name: '收件详情', exact: true })
    await detail.getByText(/lin01/).waitFor()
    check(traceReads === beforeDirect, '身份核对失败、重试或打开原件时擅自加载完整轨迹')

    await page.goto(origin + '/assistant?workboard=tasks&item=venue')
    await page.getByRole('button', { name: '在对话中跟进' }).click()
    const editor = page.getByRole('textbox', { name: '向助理发送消息，@ 引用资源', exact: true })
    await editor.and(page.locator('[contenteditable="true"]')).waitFor()
    await page.waitForFunction(() => document.querySelector('[role="textbox"][contenteditable="true"]')?.innerText.trim())
    check(sentInputs === 0, '打开收件引用和填写工作台草稿均不能自动提交')
    await editor.fill('@')
    await page.getByText('普通对话标题', { exact: true }).waitFor()
    const mentionItems = page.locator('.mention-popup:visible .mention-item')
    const targetIndex = await mentionItems.evaluateAll(items => items.findIndex(item => item.textContent.includes('普通对话标题')))
    const activeIndex = await mentionItems.evaluateAll(items => items.findIndex(item => item.classList.contains('active')))
    check(targetIndex >= 0 && activeIndex >= 0, '@候选缺少目标对话或当前键盘选中项')
    const candidateCount = await mentionItems.count()
    for (let step = 0; step < (targetIndex - activeIndex + candidateCount) % candidateCount; step++) {
      await page.keyboard.press('ArrowDown')
    }
    check((await page.locator('.mention-popup:visible .mention-item.active').innerText()).includes('普通对话标题'), '@键盘未选中目标对话')
    await page.keyboard.press('Enter')
    check((await editor.innerText()).includes('普通对话标题'), '@键盘选择未插入对话引用')
    await editor.fill('')
    await page.keyboard.press('Escape')
    chat = page.locator('.assistant-workspace > .chat > .chat-content-container > .chat-main')
    await chat.locator('.history-display-item').nth(12).waitFor()
    await page.waitForTimeout(400)
    const sidePanel = page.locator('.assistant-workspace > .chat > .side-panel--file.is-visible')
    const openStart = async () => {
      await page.getByRole('button', { name: '打开侧边栏', exact: true }).click()
      await sidePanel.waitFor()
      await sidePanel.evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished.catch(() => {}))))
      const plus = sidePanel.getByRole('button', { name: '新建开始页', exact: true })
      if (await plus.isVisible()) await plus.click()
    }
    const assistantTop = await placeAnchor()
    await page.setViewportSize({ width: 1440, height: 960 })
    await assertAnchor(assistantTop, '助理主对话宽度改变')
    const openAssistantTrace = async () => {
      await openStart()
      await sidePanel.getByRole('button', { name: '查看完整轨迹', exact: true }).click()
    }
    await openAssistantTrace()
    await page.locator('.panel-session-chat:visible').waitFor()
    chat = page.locator('.panel-session-chat:visible .chat-main')
    await chat.locator('.history-display-item').nth(12).waitFor()
    await page.waitForTimeout(400)
    const traceTop = await placeAnchor()
    await page.setViewportSize({ width: 1024, height: 960 })
    await assertAnchor(traceTop, '右侧轨迹宽度改变')
    await page.getByRole('button', { name: '隐藏侧边栏', exact: true }).click()
    chat = page.locator('.assistant-workspace > .chat > .chat-content-container > .chat-main')
    await page.setViewportSize({ width: 1640, height: 960 })
    await page.waitForTimeout(400)
    const beforeProfile = await placeAnchor()
    const options = page.getByRole('button', { name: '助理选项' })
    const beforeOptions = overviewReads
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await options.click()
    const links = page.getByRole('region', { name: '助理选项', exact: true })
    await links.waitFor()
    const transitions = await page.locator('.assistant-workspace > .chat > :is(.side-panel, .chat-header, .chat-content-container)').evaluateAll(
      elements => elements.flatMap(el => getComputedStyle(el).transitionDuration.split(',').map(parseFloat))
    )
    check(transitions.length > 0 && transitions.every(duration => duration === 0), '减少动态效果时仍有面板或布局过渡')
    check(overviewReads === beforeOptions, '打开选项时不应预读收件和动态')
    await links.getByRole('button', { name: '工作动态' }).click()
    const profile = sidePanel.getByRole('region', { name: '动态', exact: true })
    await profile.waitFor()
    await page.emulateMedia({ reducedMotion: null })
    await page.waitForTimeout(350)
    const refreshActivity = profile.getByRole('button', { name: '刷新动态', exact: true })
    await refreshActivity.focus()
    await assertAnchor(beforeProfile, '助理面板打开后保持阅读')
    await page.setViewportSize({ width: 1024, height: 960 })
    await assertAnchor(beforeProfile, '助理面板重排后保持阅读')
    check(await refreshActivity.evaluate(el => el === document.activeElement), '助理面板重排后丢失键盘焦点')

    await editor.fill('帮我回顾')
    const usageEntry = chat.getByRole('button', { name: '上下文使用情况' })
    await usageEntry.press('Enter')
    check(await profile.isVisible(), '用量入口意外关闭助理面板')
    const statePanel = page.getByRole('region', { name: '状态', exact: true })
    await statePanel.waitFor()
    const stats = await statePanel.locator('.token-usage-context-card').boundingBox()
    const scrollArea = await statePanel.locator('.state-panel-body').boundingBox()
    check(stats.y >= scrollArea.y && stats.y < scrollArea.y + scrollArea.height, '用量入口未定位到上下文用量卡片')
    await page.keyboard.press('Escape')
    check(await usageEntry.evaluate(el => el === document.activeElement), 'Escape 未返回用量入口')
    const tasks = profile.getByRole('region', { name: '委派任务' })
    const history = tasks.getByRole('button', { name: /已完成\s*1/ })
    await history.focus()
    await page.keyboard.press('Enter')
    const citeTask = tasks.getByRole('button', { name: '在对话中引用：核对上周的发布记录' })
    await citeTask.focus()
    const beforeReference = sentInputs
    await page.keyboard.press('Enter')
    const token = editor.locator('[data-mention-type="session"]')
    check(await token.getAttribute('data-mention-value') === 'completed-task 核对上周的发布记录', '已完成任务引用丢失原会话 ID')
    await page.keyboard.type('?')
    const draft = await editor.innerText()
    check(draft.startsWith('帮我回顾') && draft.endsWith('?') && draft.indexOf('?') > draft.indexOf('发布记录'), '引用破坏草稿或未将光标放回引用末尾')
    check(sentInputs === beforeReference, '引用任务时擅自提交了 Input')
    await options.click()
    await links.getByRole('button', { name: '收件箱', exact: true }).click()
    await sidePanel.getByRole('tab', { name: '收件箱', selected: true }).waitFor()
    const filter = sidePanel.getByRole('button', { name: '筛选', exact: true })
    await filter.press('Enter')
    const filters = page.getByRole('region', { name: '筛选收件' })
    await filters.waitFor()
    await page.keyboard.press('Escape')
    await filters.waitFor({ state: 'hidden' })
    check(await filter.evaluate(el => el === document.activeElement), '关闭收件筛选后焦点未回到筛选按钮')
    const eventRow = sidePanel.getByRole('button', { name: '查看来信 PR #27 有一条讨论' })
    await eventRow.click()
    const source = detail.getByRole('link', { name: /查看原文/ })
    check(await source.getAttribute('href') === sourceUrl, '原文链接未定位到该条评论')
    check((await editor.innerText()) === draft && sentInputs === beforeReference, '打开外部来信时修改了草稿或擅自发送')
    await page.context().route('https://github.com/**', route => route.fulfill({ body: '原评论' }))
    try {
      const popup = page.waitForEvent('popup')
      await source.click()
      const original = await popup
      await original.waitForURL(sourceUrl)
      await original.close()
    } finally {
      await page.context().unroute('https://github.com/**')
    }
    await options.click()
    const devices = page.getByRole('region', { name: '我的设备' })
    const sandbox = devices.getByRole('button', { name: /沙盒浏览器/ })
    await sandbox.waitFor()
    check(await sandbox.getByRole('img', { name: /离线/ }).isVisible(), '不应按设备名称匹配同名浏览器')
    await sandbox.click()
    await sidePanel.getByRole('tab', { name: '浏览器', selected: true }).waitFor()
    // 等测试接口确认手动提交，避免请求刚发出、计数尚未更新时就开始验证打开原件。
    const [response] = await Promise.all([
      page.waitForResponse(res => res.request().method() === 'POST' && res.url().endsWith('/events')),
      page.getByRole('button', { name: '发送消息', exact: true }).click()
    ])
    const request = response.request()
    check(sentInputs === beforeReference + 1, '手动发送没有产生唯一一条 Input')
    const [event] = request.postDataJSON().events
    check(request.url() === origin + '/api/v1/agents/me/assistant/sessions/reading-thread/events', '任务引用改变了提交目标')
    check(event.input[0].content[0].text === '帮我回顾 @session:"completed-task 核对上周的发布记录" ?', '请求丢失草稿或原任务引用')
    const beforeLetter = sentInputs
    const currentDraft = await editor.innerText()
    await chat.getByRole('button', { name: /小林.*核对会议安排/ }).click()
    await detail.getByText(letter.content, { exact: true }).waitFor()
    check((await editor.innerText()) === currentDraft && sentInputs === beforeLetter, '打开站内信时修改了草稿或擅自发送')
    const mailbox = sidePanel.getByRole('region', { name: '助理收件箱' })
    await detail.getByText(sentMail.content, { exact: true }).waitFor()
    await detail.getByRole('button', { name: '加载更早的往来' }).click()
    const earliest = detail.getByText(earlierMail.title, { exact: true })
    await earliest.waitFor()
    await page.evaluate(async () => {
      Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })
      document.dispatchEvent(new Event('visibilitychange'))
      await new Promise(resolve => setTimeout(resolve, 0))
      delete document.visibilityState
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await page.waitForTimeout(150)
    check(await earliest.isVisible(), '切回前台丢失已加载的往来')
    const backToList = mailbox.getByRole('button', { name: '收件箱', exact: true })
    if (await backToList.isVisible()) await backToList.click()
    await mailbox.getByRole('button', { name: '已发送', exact: true }).click()
    await mailbox.getByRole('button', { name: /查看发给 小林 的站内信/ }).click()
    const sentDetail = mailbox.getByRole('article', { name: '已发送详情' })
    await sentDetail.getByText(letter.content, { exact: true }).waitFor()
    check(await sentDetail.getByRole('button').count() === 0, '已发送原件不可代替来信发起回复')
    await chat.getByRole('button', { name: /小林.*核对会议安排/ }).click()
    await detail.getByText(letter.content, { exact: true }).waitFor()
    await editor.fill('核对下周安排')
    await detail.getByRole('button', { name: '引用到对话', exact: true }).first().click()
    await editor.filter({ hasText: /lin01.*核对会议安排/ }).waitFor()
    const draftWithReference = await editor.innerText()
    check(draftWithReference.includes('核对下周安排') && !draftWithReference.includes(letter.content) && sentInputs === beforeLetter,
      '引用应保留原草稿，仅加入发件身份和标题，不能夹带正文或自动发送')
    const released = await page.evaluate(async () => {
      const { useUserStore } = await import('/src/modules/identity/model/user.js')
      const { useSessionRuntimeStore } = await import('/src/modules/session/model/sessionRuntime.js')
      const runtime = useSessionRuntimeStore()
      const before = Object.keys(runtime.threadMessages).length
      useUserStore().logout()
      await new Promise(resolve => requestAnimationFrame(resolve))
      return { before, after: Object.keys(runtime.threadMessages).length }
    })
    check(released.before > 0 && released.after === 0, '退出登录后阅读器保留旧 Thread 消费者')
  } finally {
    agentReady.resolve()
    coldState.resolve()
    assistantQueue.resolve()
    await page.emulateMedia({ reducedMotion: null })
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
  return { logoutRelease: true, readingPosition: true, bottomFollow: true, manualScroll: true, navigationNames: true, widths: [1440, 1024] }
}
