// 在独立浏览器验证显式保存和已持久计划的操作，所有请求使用本地夹具。
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const agent = { agent_id: 'default-chatbot', name: '对话智能体', can_run: true }
  const attempts = []
  const updates = []
  const runs = []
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
      if (attempts.length === 1) return route.fulfill({ status: 503, json: {} })
      return route.fulfill({ json: created })
    }
    if (request.method() === 'PATCH' && pathname === '/api/scheduled-tasks/replayed-plan') {
      const payload = request.postDataJSON()
      updates.push(payload)
      created = { ...created, ...payload }
      if (payload.agent_slug === agent.agent_id) Object.assign(created, { is_assistant: false, agent_name: null })
      if ('enabled' in payload) {
        created.schedule_enabled = payload.enabled
        if (created.status === 'ended') {
          created.enabled = false
          if (!payload.enabled) created.pending_automatic_check = false
        } else {
          created.status = payload.enabled ? 'active' : 'paused'
        }
      }
      if ('check_script_path' in payload) created.check_error = null
      return route.fulfill({ json: created })
    }
    if (request.method() === 'POST' && pathname === '/api/scheduled-tasks/replayed-plan/run-now') {
      runs.push({ ...request.postDataJSON(), prompt: created.prompt })
      if (runs.length === 1) {
        created = { ...created, status: 'ended', stop_reason: 'trigger_limit', trigger_count: created.max_trigger_count }
        return route.fulfill({ status: 503, json: {} })
      }
      return route.fulfill({ json: { id: 'manual-run', status: 'completed' } })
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
  // 使用请求回执同步操作，列表刷新也要等上一次请求返回。
  const submit = async (button, method, suffix = '') => {
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === method &&
        new URL(response.url()).pathname === '/api/scheduled-tasks' + suffix),
      button.click()
    ])
    await response.finished()
  }
  const refresh = () => submit(page.getByRole('button', { name: '刷新计划任务', exact: true }), 'GET')
  try {
    await page.setViewportSize({ width: 1600, height: 960 })
    await page.goto(origin + '/extensions?tab=schedules')
    await page.getByRole('button', { name: '新建任务', exact: true }).click()
    const name = page.getByRole('textbox', { name: '任务名称', exact: true })
    await name.waitFor()
    check(await name.evaluate(input => input === document.activeElement &&
      input.selectionStart === 0 && input.selectionEnd === input.value.length), '新建时应选中任务名称')
    await name.fill('重试计划')
    await page.locator('#plan-check-script').fill('agents/tasks/check.sh')
    await page.getByRole('radio', { name: '单次', exact: true }).check()
    await page.getByLabel('执行日期和时间', { exact: true }).fill('2070-10-10T13:20')
    const deadline = page.getByLabel('结束时间', { exact: true })
    await deadline.fill('2070-10-09T13:20')
    check(await deadline.getAttribute('aria-invalid') === 'true', '结束时间早于执行时间时应标记无效')
    await deadline.fill('2070-10-11T13:20')
    const prompt = page.getByRole('textbox', { name: '任务描述', exact: true })
    await prompt.fill('生成摘要')

    const save = page.getByRole('button', { name: '保存', exact: true })
    await submit(save, 'POST')
    check(attempts[0]?.max_trigger_count === null, '保存时应提交空的执行次数上限')
    check(attempts[0]?.ends_at?.startsWith('2070-10-11T13:20'), '单次计划应保留结束时间')
    await name.focus()
    check(!await name.evaluate(el => el === document.activeElement), '结果待确认时不能编辑原请求')
    await refresh()
    const list = page.getByRole('complementary', { name: '计划任务列表' })
    await list.getByText('重试计划', { exact: true }).waitFor()

    await submit(save, 'POST')
    check(attempts.length === 2 && attempts[0].request_id && JSON.stringify(attempts[1]) === JSON.stringify(attempts[0]),
      '重试未发送原创建请求')
    check(await list.getByText('重试计划', { exact: true }).count() === 1, '重放回执造成重复计划')

    created = { ...created, max_trigger_count: 3, check_error: null }
    await refresh()
    await page.waitForFunction(() => document.getElementById('plan-max-trigger-count')?.value === '3')
    const resave = page.getByRole('button', { name: '重新保存脚本', exact: true })
    await resave.waitFor()
    const checkScript = page.locator('#plan-check-script')
    await checkScript.fill('agents/tasks/replacement.sh')
    await resave.waitFor({ state: 'hidden' })
    await checkScript.fill('agents/tasks/check.sh')
    await resave.waitFor()

    await prompt.fill('')
    await submit(page.getByRole('button', { name: '暂停', exact: true }), 'PATCH', '/replayed-plan')
    check(updates.length === 1 && JSON.stringify(updates[0]) === '{"enabled":false}',
      '暂停应只修改已保存计划的开启状态')
    check((await prompt.inputValue()) === '', '暂停不应覆盖非法草稿')

    const runNow = page.getByRole('button', { name: '立即运行', exact: true })
    await submit(runNow, 'POST', '/replayed-plan/run-now')
    await refresh()
    await submit(runNow, 'POST', '/replayed-plan/run-now')
    await page.getByRole('button', { name: '删除任务', exact: true, disabled: false }).waitFor()
    check(await runNow.isDisabled(), '确认最后一次运行后应禁止发起新的立即运行')
    check(runs.length === 2 && runs[0].request_id && runs[0].request_id === runs[1].request_id &&
      runs.every(run => run.prompt === '生成摘要'), '立即运行应使用已保存的配置和原请求编号重试')

    await prompt.fill('已更新的描述')
    await submit(resave, 'PATCH', '/replayed-plan')
    check(updates.length === 2 && JSON.stringify(updates[1]) === '{"check_script_path":"agents/tasks/check.sh"}',
      '重登记检查脚本应只提交已保存路径')
    check((await prompt.inputValue()) === '已更新的描述', '重登记脚本不应覆盖草稿')

    const close = page.getByRole('button', { name: '关闭任务详情', exact: true })
    await close.click()
    await page.getByRole('button', { name: '继续编辑', exact: true }).click()
    check(updates.length === 2 && (await prompt.inputValue()) === '已更新的描述',
      '取消离开应保留草稿且不发送保存请求')
    await submit(save, 'PATCH', '/replayed-plan')
    check(updates.length === 3 && JSON.stringify(updates[2]) === '{"prompt":"已更新的描述"}',
      '保存应只提交本次草稿更改的字段')

    await prompt.fill('将丢弃的描述')
    await close.click()
    await page.getByRole('button', { name: '放弃并离开', exact: true }).click()
    await prompt.waitFor({ state: 'hidden' })
    await list.getByText('重试计划', { exact: true }).click()
    check(updates.length === 3 && (await prompt.inputValue()) === '已更新的描述', '放弃后应打开已保存的配置')

    created = {
      ...created, max_trigger_count: null, status: 'ended', stop_reason: 'deadline', enabled: false,
      schedule_enabled: true, pending_automatic_check: true
    }
    await refresh()
    await page.waitForFunction(() => document.getElementById('plan-max-trigger-count')?.value === '')
    const pause = page.getByRole('button', { name: '暂停', exact: true })
    await submit(pause, 'PATCH', '/replayed-plan')
    await pause.waitFor({ state: 'hidden' })
    check(JSON.stringify(updates.at(-1)) === '{"enabled":false}', '已经结束且有自动检查的计划仍可暂停')

    await prompt.fill('另一入口删除计划时的草稿')
    created = null
    await refresh()
    await list.getByText('重试计划', { exact: true }).waitFor({ state: 'hidden' })
    check(await save.isDisabled(), '已删除的计划不能保存')
    check((await prompt.inputValue()) === '另一入口删除计划时的草稿', '刷新不能丢弃已删除计划的草稿')
    await close.click()
    await page.getByRole('button', { name: '继续编辑', exact: true }).click()
    check((await prompt.inputValue()) === '另一入口删除计划时的草稿', '取消离开应保留已删除计划的草稿')
    await close.click()
    await page.getByRole('button', { name: '放弃并离开', exact: true }).click()
    await prompt.waitFor({ state: 'hidden' })

    // 另建会话执行的计划可切换智能体。普通智能体不应继承助理固定的完全授权。
    created = {
      ...attempts[0], id: 'replayed-plan', name: '检查待办', enabled: true, status: 'active', target: 'new',
      agent_slug: 'assistant-sample', agent_name: '我的助理', is_assistant: true, tool_approval_mode: 'always_trust'
    }
    await refresh()
    await page.getByText(created.name, { exact: true }).first().click()
    const runner = page.getByRole('button', { name: created.agent_name, exact: true })
    await runner.waitFor()
    check(!await page.getByRole('button', { name: /^(请求审批|完全信任)$/ }).count(), '助理计划不应提供可修改的审批选项')
    await runner.click()
    await page.getByRole('menuitemradio', { name: agent.name }).click()
    await submit(save, 'PATCH', '/replayed-plan')
    const change = updates.at(-1)
    check(change.agent_slug === agent.agent_id && change.tool_approval_mode === 'default', '切换普通智能体时应恢复审批')
  } finally {
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
