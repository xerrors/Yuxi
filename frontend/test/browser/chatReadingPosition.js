// 固定公开协议数据验证真实页面重排；不调用模型或写入业务记录。
// playwright-cli -s=reading-ui run-code --filename=frontend/test/browser/chatReadingPosition.js
// prettier-ignore
async page => {
  await page.unrouteAll({ behavior: 'wait' })
  const check = (ok, message) => { if (!ok) throw new Error(message) }
  const origin = page.url().split('/').slice(0, 3).join('/')
  const agentReady = Promise.withResolvers()
  const coldState = Promise.withResolvers()
  const compression = Promise.withResolvers()
  let compressionRequests = 0
  let delayState = false
  const agent = { agent_id: 'reading-agent', name: '阅读测试智能体', can_run: true, is_default: true, config_json: { context: { model: 'fixture:chat' } }, configurable_items: {}, metadata: {} }
  const thread = { id: 'reading-thread', object: 'agent.session', status: 'completed', agent: { id: agent.agent_id }, metadata: {}, created_at: 1793400000, yuxi: { title: '对话阅读位置验证', context: {}, config: {}, current_turn: null, project_id: null } }
  const items = Array.from({ length: 24 }, (_, i) => ({
    id: `reading-message-${i}`, object: 'agent.session.item', type: 'message', role: 'user', status: 'completed', turn_id: `reading-turn-${i}`,
    content: [{ type: 'input_text', text: `阅读段落 ${i + 1}：` + '宽度改变后，正在阅读的这行文字应该留在视窗内。我们用长段落验证自动换行，不依赖固定像素或滚动百分比。'.repeat(55) }],
    yuxi: { message_id: `reading-message-${i}`, run_id: `reading-run-${i}`, created_at: new Date(1793400000000 + i * 1000).toISOString() }
  }))
  await page.route('https://api.github.com/**', route => route.fulfill({ json: {} }))
  await page.route('**/api/**', async route => {
    const path = route.request().url().split('?')[0].replace(origin, '')
    let json = { data: [], files: [], attachments: [], skills: [], projects: [], providers: [], config: {} }
    if (path.endsWith('/system/info')) json = { success: true, data: { branding: { name: '语析', logo: '/favicon.svg' } } }
    if (path.endsWith('/discovery')) json = { capabilities: { features: { knowledge: false } } }
    if (path.endsWith('/auth/me')) json = { id: 'reading-user', uid: 'reading-user', username: '阅读测试', role: 'superadmin' }
    if (path.endsWith('/check-first-run')) json = { first_run: false }
    if (path === '/api/user/config') json = { enable_memory: true }
    if (path === '/api/agent' || path === '/api/agent/reading-agent') await agentReady.promise
    if (path === '/api/agent') json = { agents: [agent] }
    if (path === '/api/mention/resources') json = {}
    if (path === '/api/agent/reading-agent') json = agent
    if (path === '/api/projects') json = []
    if (path === '/api/v1/agents/sessions') json = { data: [thread], has_more: false }
    if (path.endsWith('/reading-thread') || path.endsWith('/viewed')) json = thread
    if (path.endsWith('/navigation')) json = { session_id: thread.id, name: thread.yuxi.title, tree_root_session_id: thread.id, parent_session_id: null }
    if (path.endsWith('/items')) json = { data: items, has_more: false, yuxi: { runs: items.map((item, i) => ({ id: item.yuxi.run_id, turn_id: item.turn_id, status: 'completed', artifacts: [], created_at: new Date(1793400000000 + i * 1000).toISOString() })) } }
    if (path.endsWith('/compress') && route.request().method() === 'POST') {
      compressionRequests++
      await compression.promise
      return route.fulfill({ json: { status: 'completed' } })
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
    if (path.endsWith('/queue')) json = { inputs: [], status: 'completed', queue_paused: false }
    if (path.endsWith('/cooperation')) json = { sessions: [], members: [], edges: [] }
    if (path.endsWith('/feedback')) json = { items: [] }
    if (path.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: ': heartbeat\n\n' })
    return route.fulfill({ json })
  })
  await page.addInitScript(() => {
    localStorage.setItem('user_token', 'reading-fixture')
    localStorage.setItem('theme', 'light')
    localStorage.setItem('chat-ui-store', JSON.stringify({ sidebarCollapsed: false }))
  })
  await page.setViewportSize({ width: 1440, height: 960 })
  await page.goto(origin + '/agent/reading-thread')
  let chat = page.locator('.agent-view > .agent-session-workspace > .chat > .chat-content-container > .chat-main')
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
  const panelVisible = () => page.waitForFunction(() => Boolean(document.querySelector('.side-panel--state.is-visible')))
  const cardFocused = () => page.waitForFunction(() => document.activeElement?.classList.contains('token-usage-context-card'))
  const statsVisible = () => usageCard.evaluate(card => {
    const pane = card.closest('.state-panel-body')
    const cardBounds = card.getBoundingClientRect()
    const paneBounds = pane.getBoundingClientRect()
    return pane.scrollTop > 0 && cardBounds.top >= paneBounds.top - 1 && cardBounds.bottom <= paneBounds.bottom + 1
  })
  for (const [width, theme] of [[1440, 'light'], [1024, 'dark']]) {
    await page.setViewportSize({ width, height: 960 })
    await page.evaluate(async theme => { const { useThemeStore } = await import('/src/shared/model/theme.js'); useThemeStore().setTheme(theme) }, theme)
    await status.click()
    await panelVisible()
    const panel = page.locator('.side-panel--state.is-visible')
    const body = panel.locator('.state-panel-body')
    await body.evaluate(el => { el.scrollTop = 0 })
    await body.getByText('警告', { exact: true }).waitFor()
    await page.waitForFunction(() => {
      const body = document.querySelector('.side-panel--state.is-visible .state-panel-body')
      const card = body.querySelector('.token-usage-context-card')
      return card.getBoundingClientRect().top > body.getBoundingClientRect().bottom
    })
    await usage.dispatchEvent('pointerdown', { bubbles: true, composed: true, pointerType: 'mouse' })
    check(await usageCard.isVisible(), '用量入口的鼠标按下事件收起了状态面板')
    await usage.press('Enter')
    check(await usageCard.isVisible(), '面板打开时，用量入口误关闭状态面板')
    await cardFocused()
    const panelId = await usage.getAttribute('aria-controls')
    check(Boolean(panelId) && await usage.getAttribute('aria-expanded') === 'true', '用量入口未公布状态面板关系')
    check(await statsVisible(), '用量入口未将上下文用量卡片滚动到面板可见范围')
    if (await usageCard.getAttribute('aria-expanded') === 'false') await usageCard.click()
    const stats = panel.locator('.token-usage-model-stats')
    await stats.getByText('39.0', { exact: true }).waitFor()
    await stats.getByText('50%', { exact: true }).waitFor()
    await page.screenshot({ path: '/tmp/yuxi-usage-panel-' + theme + '.png', animations: 'disabled' })
    if (theme === 'light') {
      try {
        await panel.getByRole('button', { name: '压缩上下文', exact: true }).click()
        const busy = panel.getByRole('button', { name: '正在压缩…', exact: true })
        await busy.waitFor()
        check(await busy.isDisabled() && compressionRequests === 1, '压缩进行时应禁用再次提交')
      } finally {
        compression.resolve()
      }
      await panel.getByRole('button', { name: '压缩上下文', exact: true }).waitFor()
    }
    await status.click()
    await page.waitForFunction(() => !document.querySelector('.side-panel--state.is-visible'))
    await usage.click()
    await cardFocused()
    await status.click()
  }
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
  for (const label of ['对话', '智能体', '个人空间']) {
    const link = page.getByRole('link', { name: label, exact: true })
    check(await link.getAttribute('aria-label') === label, '折叠导航缺少稳定名称：' + label)
    check(await link.locator('svg[aria-hidden="true"]').count() > 0, '装饰导航图标未隐藏：' + label)
  }
  for (const theme of ['light', 'dark']) {
    await page.evaluate(async theme => { const { useThemeStore } = await import('/src/shared/model/theme.js'); useThemeStore().setTheme(theme) }, theme)
    await page.waitForTimeout(250)
    await page.screenshot({ path: '/tmp/yuxi-ordinary-reading-' + theme + '.png' })
  }
  await page.setViewportSize({ width: 1024, height: 960 })
  await page.waitForTimeout(400)
  check(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), '1024px 出现横向溢出')
  await page.screenshot({ path: '/tmp/yuxi-ordinary-reading-1024.png' })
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
  await page.unrouteAll({ behavior: 'wait' })
  return { logoutRelease: true, readingPosition: true, bottomFollow: true, manualScroll: true, navigationNames: true, widths: [1440, 1024], themes: ['light', 'dark'] }
}
