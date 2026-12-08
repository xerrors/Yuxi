// 在独立浏览器验证创建重放与同一计划的配置刷新，所有请求使用本地夹具。
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const agent = { agent_id: 'default-chatbot', name: '对话智能体', can_run: true }
  const attempts = []
  const updates = []
  let unblockPrompt
  const promptGate = new Promise(resolve => { unblockPrompt = resolve })
  let created
  await page.addInitScript(() => {
    if (!['http:', 'https:'].includes(location.protocol)) return
    localStorage.setItem('user_token', 'schedule-browser-fixture')
  })
  await page.route('**/api/**', route => {
    const request = route.request()
    const pathname = request.url().slice(origin.length).split('?')[0]
    if (request.method() === 'POST' && pathname === '/api/scheduled-tasks') {
      const payload = request.postDataJSON()
      attempts.push(payload)
      created ??= { ...payload, id: 'replayed-plan', enabled: true, status: 'active' }
      if (attempts.length === 1) return route.abort('failed')
      return route.fulfill({ json: created })
    }
    if (request.method() === 'PATCH' && pathname === '/api/scheduled-tasks/replayed-plan') {
      const payload = request.postDataJSON()
      updates.push(payload)
      return (async () => {
        if (payload.prompt === '已更新的描述') await promptGate
        created = { ...created, ...payload }
        return route.fulfill({ json: created })
      })()
    }
    if (request.method() !== 'GET') return route.fulfill({ status: 405, json: {} })
    if (pathname.endsWith('/runs') && request.url().includes('kind=execution')) {
      return route.fulfill({ json: {
        items: [{ id: 'execution', phase: 'execution', trigger: 'scheduled', status: 'completed' }], total: 1, offset: 0
      } })
    }
    const fixtures = {
      '/api/auth/me': { id: 1, uid: 'schedule-fixture-user', username: '测试用户', role: 'user' },
      '/api/agent': { agents: [agent] },
      '/api/agent/default-chatbot': { agent },
      '/api/projects': [],
      '/api/scheduled-tasks': { jobs: created ? [created] : [] }
    }
    return route.fulfill({ json: fixtures[pathname] ?? { items: [], data: [], capabilities: { features: { knowledge: false } } } })
  })
  try {
    await page.setViewportSize({ width: 1600, height: 960 })
    await page.goto(origin + '/agent-manage?tab=schedules')
    await page.getByRole('button', { name: '新建任务', exact: true }).click()
    const name = page.getByRole('textbox', { name: '任务名称', exact: true })
    await page.waitForFunction(() => {
      const input = document.activeElement
      return input?.getAttribute('aria-label') === '任务名称' && input.selectionStart === 0 && input.selectionEnd === input.value.length
    })
    await name.fill('重试计划')
    const limit = page.getByPlaceholder('不限次数', { exact: true })
    check(await limit.inputValue() === '', '新计划的执行次数上限应为空')
    await page.locator('#plan-check-script').fill('agents/tasks/check.sh')
    check(await limit.inputValue() === '', '添加脚本后执行次数上限应继续留空')
    await page.getByRole('radio', { name: '单次', exact: true }).check()
    await page.getByLabel('执行日期和时间', { exact: true }).fill('2070-10-10T13:20')
    const deadline = page.getByLabel('结束时间', { exact: true })
    await deadline.fill('2070-10-09T13:20')
    await page.getByText('结束时间须晚于单次执行时间', { exact: true }).waitFor()
    await deadline.fill('2070-10-11T13:20')
    await page.getByRole('textbox', { name: '任务描述', exact: true }).fill('生成摘要')

    const save = page.getByRole('button', { name: '保存', exact: true })
    await save.click()
    await page.getByText('创建结果待确认，请点击保存重试。', { exact: true }).waitFor()
    check(attempts[0]?.max_trigger_count === null, '保存时应提交空的执行次数上限')
    check(attempts[0]?.ends_at?.startsWith('2070-10-11T13:20'), '单次计划应保留结束时间')
    check(await name.evaluate(el => Boolean(el.closest('[inert]'))), '结果不明时表单仍能修改')
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    const list = page.getByRole('complementary', { name: '计划任务列表' })
    await list.getByText('重试计划', { exact: true }).waitFor()

    await save.click()
    await page.getByText('已保存', { exact: true }).waitFor()
    check(attempts.length === 2 && attempts[0].request_id && JSON.stringify(attempts[1]) === JSON.stringify(attempts[0]),
      '重试未发送原创建请求')
    check(await list.getByText('重试计划', { exact: true }).count() === 1, '重放回执造成重复计划')

    created = { ...created, max_trigger_count: 3, check_error: '脚本需要重新确认' }
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    await page.waitForFunction(() => document.getElementById('plan-max-trigger-count')?.value === '3')
    const resave = page.getByRole('button', { name: '重新保存脚本', exact: true })
    await resave.waitFor()
    const checkScript = page.locator('#plan-check-script')
    await checkScript.fill('agents/tasks/replacement.sh')
    await resave.waitFor({ state: 'hidden' })
    await checkScript.fill('agents/tasks/check.sh')
    await resave.waitFor()
    const promptPatch = page.waitForRequest(request => request.method() === 'PATCH' && request.postDataJSON()?.prompt === '已更新的描述')
    await page.getByRole('textbox', { name: '任务描述', exact: true }).fill('已更新的描述')
    await resave.click()
    await promptPatch
    await checkScript.fill('agents/tasks/replacement.sh')
    unblockPrompt()
    await page.getByText('已自动保存', { exact: true }).waitFor()
    created = { ...created, max_trigger_count: null, status: 'ended', stop_reason: 'deadline', enabled: false }
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    await page.getByText('截止时间内没有可执行的排期', { exact: true }).waitFor()
    await page.waitForFunction(() => document.getElementById('plan-max-trigger-count')?.value === '')
    check(await checkScript.inputValue() === 'agents/tasks/replacement.sh' &&
      !updates.some(payload => payload.check_script_path === 'agents/tasks/check.sh'),
    '等待自动保存时执行的脚本重存应保留新编辑的路径')
    const history = page.getByRole('region', { name: '运行历史记录' })
    await history.getByText('执行', { exact: true }).click()
    await history.getByText('已完成', { exact: true }).waitFor()
  } finally {
    unblockPrompt()
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
