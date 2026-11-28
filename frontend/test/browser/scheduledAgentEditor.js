// 打开本地前端后，在独立浏览器运行此脚本。
// 使用隔离的任务定义、PATCH 和历史响应，验证浏览器实际发出的请求。
// prettier-ignore
async (page) => {
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  await page.unrouteAll({ behavior: 'ignoreErrors' })
  await page.addInitScript(() => {
    localStorage.setItem('user_token', 'schedule-browser-fixture')
    localStorage.setItem('theme', 'light')
  })
  const agent = { agent_id: 'default-chatbot', name: '对话智能体', can_run: true }
  await page.route('**/api/**', route => {
    const request = route.request()
    const path = request.url().match(/\/api\/[^?]+/)[0]
    const fixtures = {
      '/api/auth/me': { id: 1, uid: 'schedule-fixture-user', username: '测试用户', role: 'user' },
      '/api/agent': { agents: [agent, { ...agent, agent_id: 'secondary-agent', name: '摘要智能体' }] },
      '/api/agent/default-chatbot': { agent },
      '/api/system/info': { success: true, data: { branding: { name: 'Yuxi', logo: '/favicon.svg' } } },
      '/api/system/discovery': { capabilities: { features: { knowledge: false } } }
    }
    check(request.method() === 'GET', '没有显式夹具的请求不得写入')
    return route.fulfill({ json: fixtures[path] ?? { items: [], agents: [], data: [], backends: [] } })
  })
  const job = {
    id: 'schedule-layout-fixture', name: '天气预报', enabled: true,
    prompt: '对比苏州和北京未来七天的天气，整理温度、湿度和天气变化。',
    project_id: 'layout-project', agent_slug: 'default-chatbot', model_spec: 'deepseek:deepseek-chat',
    cron_expression: '0 9 * * *', timezone: 'Asia/Shanghai', tool_approval_mode: 'default',
    target: 'new'
  }
  const endedJob = {
    ...job, id: 'once-bound-fixture', name: '单次总结', enabled: false, status: 'ended',
    cron_expression: null, at: '2026-10-01T09:30:00+08:00', target: 'this_session',
    target_thread_id: 'fixture-thread', next_run_at_local: null, timezone: '+08:00'
  }
  const history = [
      { id: 'run-one', trigger: 'scheduled', status: 'completed', scheduled_for: '2026-09-11T01:00:00Z', session_available: true, thread_id: 'fixture-thread' },
      { id: 'run-two', trigger: 'manual', status: 'interrupted', scheduled_for: '2026-09-10T03:12:00Z', session_available: true, thread_id: 'fixture-thread', error_message: '需要用户审批工具操作' }
  ]
  await page.route('**/api/scheduled-tasks/schedule-layout-fixture/run-now', route =>
    route.fulfill({ json: { id: 'run-one', status: 'completed' } }))
  let receivedPatch
  await page.route('**/api/scheduled-tasks/*/runs?*', route =>
    route.fulfill({ json: { items: history, total: history.length, offset: 0, limit: 10 } }))
  await page.route('**/api/scheduled-tasks/schedule-layout-fixture', route => {
    check(route.request().method() === 'PATCH', '更新必须使用 PATCH')
    receivedPatch = route.request().postDataJSON()
    Object.assign(job, receivedPatch)
    return route.fulfill({ json: job })
  })
  let boundPatch
  await page.route('**/api/scheduled-tasks/once-bound-fixture', route => {
    check(route.request().method() === 'PATCH', '更新单次任务必须使用 PATCH')
    boundPatch = route.request().postDataJSON()
    Object.assign(endedJob, boundPatch)
    if (boundPatch.at) Object.assign(endedJob, { status: 'active', enabled: true, next_run_at_local: boundPatch.at })
    return route.fulfill({ json: endedJob })
  })
  let projectRequests = 0
  let releaseRefresh
  let delayRefresh = false
  await page.route('**/api/projects', async route => {
    check(route.request().method() === 'GET', '测试不得写入项目')
    projectRequests++
    if (delayRefresh) {
      delayRefresh = false
      await new Promise(resolve => { releaseRefresh = resolve })
    }
    await route.fulfill({ json: [{ id: 'layout-project', name: '天气', selection_status: 'selectable', status: 'active' }] })
  })
  let postedOnce
  await page.route('**/api/scheduled-tasks', route => {
    if (route.request().method() === 'POST') {
      postedOnce = route.request().postDataJSON()
      return route.fulfill({ json: { id: 'created-once-fixture', status: 'active', enabled: true, ...postedOnce } })
    }
    check(route.request().method() === 'GET', '禁止使用其他方法写任务')
    return route.fulfill({ json: { jobs: [job, endedJob] } })
  })
  await page.setViewportSize({ width: 1440, height: 1000 })
  await page.goto(await page.evaluate(() => location.origin + '/agent-manage?tab=schedules'))
  await page.locator('.task-row').first().waitFor()
  const expand = page.getByRole('button', { name: '展开侧边栏', exact: true })
  if (await expand.isVisible()) await expand.click()
  await page.locator('.project-row').filter({ hasText: '天气' }).waitFor()
  const before = projectRequests
  await page.locator('.task-row').filter({ hasText: '天气预报' }).click()
  const name = page.getByRole('textbox', { name: '任务名称', exact: true })
  await name.waitFor()
  await page.waitForTimeout(300)
  check(await name.evaluate(el => document.activeElement === el && el.selectionEnd === el.value.length), '打开详情必须聚焦并选中名称')
  check(projectRequests === before, '打开详情不得重新加载已缓存项目')
  job.prompt = '另一个客户端已修改指令'
  const location = page.getByLabel('执行位置', { exact: true })
  await location.selectOption({ label: '新建会话并复用' })
  await page.getByText('已自动保存', { exact: true }).waitFor()
  check(JSON.stringify(receivedPatch) === '{"target":"new_once"}', '执行位置应单独保存')
  check(job.prompt === '另一个客户端已修改指令', '不得覆盖其他客户端的指令')
  await page.locator('.task-row').filter({ hasText: '天气预报' }).click()
  await name.fill('天气预报更新')
  await page.getByText('已自动保存', { exact: true }).waitFor()
  check(JSON.stringify(receivedPatch) === '{"name":"天气预报更新"}', '再次选择当前任务应保留已保存字段基线')
  await page.getByRole('button', { name: '立即运行', exact: true }).click()
  await page.getByText('本次运行已完成', { exact: true }).waitFor()
  delayRefresh = true
  await page.locator('.setting-control').getByRole('button', { name: '天气', exact: true }).click()
  await page.locator('.project-loading').waitFor()
  check(await page.locator('.project-row').filter({ hasText: '天气' }).isVisible(), '刷新期间侧边栏项目必须保留')
  check(await page.getByText('正在加载项目...', { exact: true }).count() === 0, '侧边栏不得闪现刷新提示')
  releaseRefresh()
  await page.locator('.project-loading').waitFor({ state: 'hidden' })
  await page.locator('.action-dropdown-panel:visible').press('Escape')
  await page.locator('.action-dropdown-panel').waitFor({ state: 'hidden' })
  const row = page.locator('.run-row').first()
  const beforeHover = await row.boundingBox()
  await row.hover()
  const metrics = await row.evaluate(el => {
    const r = el.getBoundingClientRect(), text = el.firstElementChild.getBoundingClientRect()
    return { inset: text.left - r.left, background: getComputedStyle(el).backgroundColor }
  })
  check(metrics.inset >= 12, '历史记录悬浮背景必须有水平内边距')
  check((await row.boundingBox()).width === beforeHover.width, '悬浮不得改变行宽')
  const alignment = await page.locator('.frequency-content').evaluate(el => {
    const label = el.firstElementChild.getBoundingClientRect(), options = el.lastElementChild.getBoundingClientRect()
    return Math.abs(label.top + label.height / 2 - options.top - options.height / 2)
  })
  check(alignment < 1, '重复频率标签与选项必须垂直居中')
  await page.screenshot({ path: '/tmp/yuxi-schedule-light.png' })
  await page.evaluate(() => document.documentElement.classList.add('dark'))
  await page.screenshot({ path: '/tmp/yuxi-schedule-dark.png' })
  await page.evaluate(() => document.documentElement.classList.remove('dark'))
  await page.getByRole('button', { name: '折叠侧边栏', exact: true }).click()
  await page.setViewportSize({ width: 480, height: 844 })
  await page.waitForTimeout(200)
  check(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), '窄屏不得横向溢出')
  await page.getByRole('radio', { name: '单次', exact: true }).check()
  await page.locator('input[type="datetime-local"]').fill('2070-10-01T10:15')
  await page.getByText('已自动保存', { exact: true }).waitFor()
  check(receivedPatch.at === '2070-10-01T10:15:00+08:00' && receivedPatch.cron_expression === null, '切换为单次任务应保存新计划')
  check(!Object.hasOwn(receivedPatch, 'timezone') && job.timezone === 'Asia/Shanghai', '切换频率时保留任务时区')
  await page.screenshot({ path: '/tmp/yuxi-schedule-narrow.png' })
  await page.getByRole('button', { name: '关闭任务详情' }).click()
  await page.getByRole('button', { name: /^已结束/ }).click()
  check(await page.locator('.task-row').count() === 1, '已结束筛选只显示已结束任务')
  await page.locator('.task-row').filter({ hasText: '单次 2026-10-01 09:30' }).click()
  const time = page.getByLabel('执行日期和时间', { exact: true })
  await time.waitFor()
  check((await time.inputValue()).startsWith('2026-10-01T09:30'), '单次时间应在任务时区中恢复')
  await page.getByText('已绑定会话', { exact: true }).waitFor()
  check(await page.getByLabel('执行位置', { exact: true }).count() === 0, '不提供修改已有会话绑定的输入')
  check(await page.getByRole('button', { name: '恢复', exact: true }).count() === 0, '已结束不能普通恢复')
  await page.getByRole('button', { name: '立即运行', exact: true }).waitFor()
  await page.getByText('本次运行已完成', { exact: true }).waitFor({ state: 'hidden' })
  await name.blur()
  await page.screenshot({ path: '/tmp/yuxi-schedule-once-ended.png', animations: 'disabled' })
  await name.fill('单次总结更新')
  await page.getByText('已自动保存', { exact: true }).waitFor()
  check(JSON.stringify(boundPatch) === '{"name":"单次总结更新"}', '编辑已结束任务不能顺带改写计划或绑定')
  await time.fill('2000-10-01T10:15')
  await page.getByText('请选择将来的执行日期和时间', { exact: true }).waitFor()
  check(!('at' in boundPatch), '过去的日期不能提交')
  await time.fill('2070-10-01T10:15')
  await page.getByText('已自动保存', { exact: true }).waitFor()
  check(JSON.stringify(boundPatch) === '{"at":"2070-10-01T10:15:00+08:00"}', '重新安排单次任务仅提交带偏移的执行日期')
  check(endedJob.target_thread_id === 'fixture-thread', '重新安排必须保留原会话')
  await page.getByRole('button', { name: '关闭任务详情' }).click()
  await page.getByRole('button', { name: '新建任务', exact: true }).click()
  await name.waitFor()
  check(await name.inputValue() === '新建定时任务', '新任务名称必须有可编辑默认值')
  check(await name.evaluate(el => document.activeElement === el && el.selectionStart === 0 && el.selectionEnd === el.value.length), '新建任务必须聚焦并选中默认名称')
  const agentTrigger = page.locator('.setting-control').first().getByRole('button')
  check(await page.locator('select[aria-label="执行位置"] option').count() === 2, '定时任务列表只能选择新建类目标')
  check(await page.locator('select[aria-label="执行智能体"]').count() === 0, '智能体选择不得使用原生 select')
  await agentTrigger.click()
  const agentSearch = page.getByRole('textbox', { name: '搜索智能体', exact: true })
  await agentSearch.fill('不存在的智能体-fixture')
  await page.getByRole('status').filter({ hasText: '没有匹配的智能体' }).waitFor()
  await agentSearch.fill('')
  const agentOption = page.getByRole('menu', { name: '执行智能体', exact: true }).getByRole('menuitemradio').last()
  const agentLabel = (await agentOption.innerText()).trim()
  await agentSearch.fill(agentLabel)
  await agentOption.click()
  await page.locator('.action-dropdown-panel:visible').waitFor({ state: 'hidden' })
  check((await agentTrigger.innerText()).trim() === agentLabel, '选择智能体后名称必须更新')
  await agentTrigger.click()
  check(await page.getByRole('menuitemradio', { name: agentLabel, exact: true }).getAttribute('aria-checked') === 'true', '当前智能体必须显示选中状态')
  await page.getByRole('textbox', { name: '搜索智能体', exact: true }).press('Escape')
  await page.locator('.action-dropdown-panel:visible').waitFor({ state: 'hidden' })
  check(await agentTrigger.evaluate(el => document.activeElement === el), 'Escape 关闭后焦点必须返回智能体按钮')
  await name.fill('每周摘要')
  check(await name.inputValue() === '每周摘要', '默认名称必须允许修改')
  await page.getByRole('radio', { name: '单次', exact: true }).check()
  const timezone = await page.evaluate(() => Intl.DateTimeFormat().resolvedOptions().timeZone)
  await time.fill('2070-10-10T13:20')
  await page.getByRole('textbox', { name: '任务指令', exact: true }).fill('生成摘要')
  const projectPicker = page.getByRole('region', { name: '任务 Project' })
  await projectPicker.getByRole('button', { name: '选择项目', exact: true }).click()
  await page.locator('.project-option').filter({ hasText: '天气' }).click()
  await page.getByText('已自动保存', { exact: true }).waitFor()
  check(postedOnce.cron_expression === null && postedOnce.target === 'new', '创建单次任务须提交一个计划和默认会话目标')
  check(postedOnce.timezone === timezone && /^2070-10-10T13:20:00[+-]\d\d:\d\d$/.test(postedOnce.at), '创建单次任务须提交明确时区和偏移')
  check(postedOnce.project_id === 'layout-project' && !('target_thread_id' in postedOnce), '创建时由已选项目确定范围')
  await page.unrouteAll({ behavior: 'ignoreErrors' })
  return { projectRequests, hoverInset: metrics.inset, frequencyCenterDelta: alignment, focus: 'passed', defaultName: 'passed', sidebar: 'passed', agentDropdown: 'passed', once: 'passed', binding: 'passed' }
}
