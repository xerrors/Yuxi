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
    const prompt = page.getByRole('textbox', { name: '任务描述', exact: true })
    await prompt.fill('生成摘要')

    const save = page.getByRole('button', { name: '保存', exact: true })
    await save.click()
    await page.getByText('创建结果待确认，请点击保存重试。', { exact: true }).waitFor()
    check(attempts[0]?.max_trigger_count === null, '保存时应提交空的执行次数上限')
    check(attempts[0]?.ends_at?.startsWith('2070-10-11T13:20'), '单次计划应保留结束时间')
    check(await name.evaluate(el => Boolean(el.closest('[inert]'))), '结果待确认时表单应保留原请求')
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    const list = page.getByRole('complementary', { name: '计划任务列表' })
    await list.getByText('重试计划', { exact: true }).waitFor()

    await save.click()
    await page.getByText('已保存', { exact: true }).waitFor()
    check(attempts.length === 2 && attempts[0].request_id && JSON.stringify(attempts[1]) === JSON.stringify(attempts[0]),
      '重试未发送原创建请求')
    check(await list.getByText('重试计划', { exact: true }).count() === 1, '重放回执造成重复计划')

    created = { ...created, max_trigger_count: 3, check_error: null }
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    await page.waitForFunction(() => document.getElementById('plan-max-trigger-count')?.value === '3')
    const resave = page.getByRole('button', { name: '重新保存脚本', exact: true })
    await resave.waitFor()
    const checkScript = page.locator('#plan-check-script')
    await checkScript.fill('agents/tasks/replacement.sh')
    await resave.waitFor({ state: 'hidden' })
    await checkScript.fill('agents/tasks/check.sh')
    await resave.waitFor()

    await prompt.fill('')
    await page.getByRole('button', { name: '暂停', exact: true }).click()
    await page.getByText('已暂停', { exact: true }).first().waitFor()
    check(updates.length === 1 && JSON.stringify(updates[0]) === '{"enabled":false}',
      '暂停应只修改已保存计划的开启状态')
    check((await prompt.inputValue()) === '', '暂停不应覆盖非法草稿')

    const runNow = page.getByRole('button', { name: '立即运行', exact: true })
    await runNow.click()
    await page.getByText('立即运行使用已保存的任务配置', { exact: true }).first().waitFor()
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    await page.getByText('已达到最大执行次数', { exact: true }).waitFor()
    await runNow.click()
    await page.getByText('本次运行已完成', { exact: true }).waitFor()
    check(await runNow.isDisabled(), '确认最后一次运行后应禁止发起新的立即运行')
    check(runs.length === 2 && runs[0].request_id && runs[0].request_id === runs[1].request_id &&
      runs.every(run => run.prompt === '生成摘要'), '立即运行应使用已保存的配置和原请求编号重试')

    await prompt.fill('已更新的描述')
    await Promise.all([
      page.waitForResponse(response => response.request().method() === 'PATCH' && response.url().endsWith('/api/scheduled-tasks/replayed-plan')),
      resave.click()
    ])
    check(updates.length === 2 && JSON.stringify(updates[1]) === '{"check_script_path":"agents/tasks/check.sh"}',
      '重登记检查脚本应只提交已保存路径')
    check((await prompt.inputValue()) === '已更新的描述', '重登记脚本不应覆盖草稿')

    const close = page.getByRole('button', { name: '关闭任务详情', exact: true })
    await close.click()
    await page.getByRole('button', { name: '继续编辑', exact: true }).click()
    check(updates.length === 2 && (await prompt.inputValue()) === '已更新的描述',
      '取消离开应保留草稿且不发送保存请求')
    await save.click()
    await page.getByText('已保存', { exact: true }).waitFor()
    check(updates.length === 3 && JSON.stringify(updates[2]) === '{"prompt":"已更新的描述"}',
      '保存应只提交本次草稿更改的字段')

    await prompt.fill('将丢弃的描述')
    await close.click()
    await page.getByRole('button', { name: '放弃并离开', exact: true }).click()
    await prompt.waitFor({ state: 'hidden' })
    await list.getByText('重试计划', { exact: true }).click()
    check(updates.length === 3 && (await prompt.inputValue()) === '已更新的描述', '放弃后应打开已保存的配置')

    await page.setViewportSize({ width: 1024, height: 960 })
    const actionBounds = await save.boundingBox()
    check(actionBounds && actionBounds.x + actionBounds.width <= 1024, '1024px 宽度下保存按钮应完整可见')
    created = {
      ...created, max_trigger_count: null, status: 'ended', stop_reason: 'deadline', enabled: false,
      schedule_enabled: true, pending_automatic_check: true
    }
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    await page.getByText('截止时间内没有可执行的排期', { exact: true }).waitFor()
    await page.waitForFunction(() => document.getElementById('plan-max-trigger-count')?.value === '')
    const history = page.getByRole('region', { name: '运行历史记录' })
    await history.getByText('执行', { exact: true }).click()
    await history.getByText('已完成', { exact: true }).waitFor()

    const pause = page.getByRole('button', { name: '暂停', exact: true })
    await pause.click()
    await pause.waitFor({ state: 'hidden' })
    check(JSON.stringify(updates.at(-1)) === '{"enabled":false}', '已经结束且有自动检查的计划仍可暂停')

    await prompt.fill('另一入口删除计划时的草稿')
    created = null
    await page.getByRole('button', { name: '刷新计划任务', exact: true }).click()
    await page.getByText('已删除', { exact: true }).waitFor()
    check(await save.isDisabled(), '已删除的计划不能保存')
    check((await prompt.inputValue()) === '另一入口删除计划时的草稿', '刷新不能丢弃已删除计划的草稿')
    await list.getByText('重试计划', { exact: true }).waitFor({ state: 'hidden' })
    await close.click()
    await page.getByRole('button', { name: '继续编辑', exact: true }).click()
    check((await prompt.inputValue()) === '另一入口删除计划时的草稿', '取消离开应保留已删除计划的草稿')
    await close.click()
    await page.getByRole('button', { name: '放弃并离开', exact: true }).click()
    await prompt.waitFor({ state: 'hidden' })
  } finally {
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
