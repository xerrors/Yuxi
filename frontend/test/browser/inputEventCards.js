// 在独立浏览器会话验证来源详情的键盘交互。
// playwright-cli -s=<session> run-code --filename=frontend/test/browser/inputEventCards.js
async page => {
  await page.unrouteAll({ behavior: 'wait' })
  const origin = page.url().split('/').slice(0, 3).join('/')
  const check = (value, message) => { if (!value) throw new Error(message) }
  const id = 'event-card-thread', runId = 'event-card-run', turnId = 'event-card-turn'
  const agent = { agent_id: 'default-chatbot', name: '事件展示验证', can_run: true, configurable_items: {}, config_json: { context: {} } }
  const turn = { id: turnId, status: 'completed', yuxi: { current_run_id: runId, result_run_id: runId, runs: [], output: [], waitpoint: null } }
  const session = { id, agent: { id: agent.agent_id }, status: 'completed', created_at: 1793260800,
    yuxi: { title: '事件展示验证', current_turn: turn, tool_approval_mode: 'always_trust' } }
  const wakeup = { kind: 'wakeup', title: '复查资料', content: '第一行\n第二行' }
  const item = { id: 'event-item', type: 'message', role: 'user', status: 'completed', turn_id: turnId,
    content: [{ type: 'input_text', text: '内部事件' }], yuxi: { input_id: 'wakeup', message_id: 1, run_id: runId } }

  await page.route('https://api.github.com/**', route => route.fulfill({ json: {} }))
  await page.route('**/api/**', route => {
    const path = route.request().url().split('?')[0].replace(/^https?:\/\/[^/]+/, '')
    const reply = json => route.fulfill({ json })
    if (path === `/api/agent/threads/${id}/navigation`) return reply({ session_id: id, is_assistant_main: false })
    if (path.endsWith('/input-origins')) return reply({ origins: { wakeup } })
    if (path.endsWith('/items')) return reply({ data: [item], has_more: false,
      yuxi: { runs: [{ id: runId, turn_id: turnId, status: 'completed', execution_seq: 1 }] } })
    if (path.includes(`/sessions/${id}`)) {
      if (path.endsWith('/cooperation')) return reply({ sessions: [], members: [], edges: [] })
      if (path.endsWith('/queue')) return reply({ inputs: [], status: 'ready' })
      if (path.endsWith('/state')) return reply({ agent_state: {} })
      if (path.includes('/turns/')) return reply(turn)
      return reply(session)
    }
    if (path.endsWith('/feedback')) return reply({ items: [] })
    if (path === '/api/v1/agents/sessions') return reply({ data: [session], has_more: false })
    if (path === '/api/agent') return reply({ agents: [agent] })
    if (path === '/api/agent/default-chatbot') return reply(agent)
    if (path === '/api/auth/me') return reply({ id: 1, uid: 'event-card-user', username: '事件验证用户', role: 'user' })
    if (path === '/api/projects') return reply([])
    return reply({ data: [], databases: [], models: {}, first_run: false, enabled: false })
  })
  await page.addInitScript(() => {
    if (!['http:', 'https:'].includes(location.protocol)) return
    localStorage.setItem('user_token', 'event-cards-browser-fixture')
  })
  try {
    await page.goto(`${origin}/agent/${id}`)
    const toggle = page.locator('.input-event-toggle')
    await toggle.press('Enter')
    check(await toggle.getAttribute('aria-expanded') === 'true', '键盘无法展开事件卡片')
    await page.getByRole('button', { name: /^查看内部唤醒详情/ }).press('Enter')

    const dialog = page.getByRole('dialog', { name: '内部唤醒', exact: true })
    await dialog.waitFor()
    check(await dialog.locator('.event-dialog-content').textContent() === wakeup.content, '详情未完整显示事件正文')
    await dialog.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
  } finally {
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
