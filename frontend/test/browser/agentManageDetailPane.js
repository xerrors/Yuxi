// 打开本地前端后在独立浏览器中运行，读取和保存使用隔离的智能体。
// prettier-ignore
async (page) => {
  const check = (value, message) => { if (!value) throw new Error(message) }
  await page.unrouteAll()
  page.setDefaultTimeout(7500)
  const origin = page.url().split('/').slice(0, 3).join('/')
  await page.addInitScript(() => {
    localStorage.setItem('user_token', 'agent-layout-browser-fixture')
    localStorage.setItem('theme', location.search.includes('dark=1') ? 'dark' : 'light')
    localStorage.setItem('chat-ui-store', JSON.stringify({ sidebarCollapsed: !location.search.includes('expanded=1') }))
  })
  const skills = ['数据汇总', '图像生成', '研究', '交互组件', '页面验证', '浏览器操作'].map((name, index) => ({ key: 'skill-' + index, name }))
  const agent = {
    agent_id: 'layout-fixture', name: '布局验证智能体', backend_id: 'default', can_run: true,
    can_manage: true, visibility: 'private', config_json: { context: { mcps: ['hidden-connector'], preload_skills: ['skill-3'] } }
  }
  const config = {
    model: { name: '模型', type: 'string', kind: 'llm', default: '' },
    system_prompt: { name: '系统提示词', type: 'string', kind: 'prompt', default: '回答用户的问题。' },
    mcps: { name: '连接器', type: 'list', kind: 'mcps', supports_all: true, default: [],
      description: '选择智能体直接使用的连接器，默认不直接加载；插件的连接器在插件加载后开放。',
      options: [{ key: 'search', name: '知识检索' }] },
    skills: { name: 'Skills', type: 'list', kind: 'skills', supports_all: true, default: 'all',
      description: '选择共享和内置 Skill；个人 Skill 始终可用。Skill 提供操作说明，不授予工具或连接器能力。',
      options: skills },
    preload_skills: { name: '预加载 Skills', type: 'list', kind: 'skills', supports_all: true, default: [],
      description: '创建 Agent Graph 时加载完整 Skill 说明。默认不预加载；选择全部时预加载当前已选的共享 Skill。',
      options: skills },
    plugins: { name: '插件', type: 'list', kind: 'plugins', default: [], options: [{ key: 'knowledge', name: '知识库插件' }] },
    summary_threshold: { name: '上下文摘要触发阈值 (K)', type: 'number', default: 256, description: '上下文大小超过该值时启用摘要。' },
    summary_keep_messages: { name: '摘要后保留消息数', type: 'number', default: 10 },
    summary_prompt: { name: '上下文摘要提示词', type: 'string', kind: 'prompt', default: '为以下消息生成摘要。{messages}', description: '触发上下文摘要时使用的提示词。' },
    summary_tool_result_token_limit: { name: '摘要工具结果 token 上限', type: 'number', default: 300 },
    max_execution_steps: { name: '最大执行步数', type: 'number', default: 2000 }
  }
  const second = { ...agent, agent_id: 'second-fixture', name: '第二个测试智能体' }
  const agents = [agent, second]
  let profileWrite
  const secondReadStarted = Promise.withResolvers()
  const releaseSecondRead = Promise.withResolvers()
  await page.route('**/api/**', async route => {
    const path = route.request().url().slice(origin.length).split('?')[0]
    const method = route.request().method()
    const target = agents.find((item) => path === '/api/agent/' + item.agent_id)
    if (target === second && method === 'GET') {
      secondReadStarted.resolve()
      await releaseSecondRead.promise
    }
    if (target && method === 'PUT') {
      const payload = route.request().postDataJSON()
      profileWrite = { slug: target.agent_id, payload }
      Object.assign(target, payload)
    }
    if (target) return route.fulfill({ json: { agent: { ...target, configurable_items: config } } })
    if (path.endsWith('/self-skill')) return route.fulfill({ json: { skill: null, can_manage: true } })
    const data = {
      '/api/auth/me': { id: 1, uid: 'layout-fixture', username: '布局验证', role: 'superadmin' },
      '/api/system/discovery': { capabilities: { features: { knowledge: false } } },
      '/api/system/info': { success: true, data: { branding: { name: 'Yuxi', logo: '/favicon.svg' } } },
      '/api/agent': { agents },
      '/api/agent/backends': { backends: [] },
      '/api/projects': [],
      '/api/v1/agents/sessions': { data: [], has_more: false }
    }
    check(route.request().method() === 'GET', '布局验证只应发起读取')
    return route.fulfill({ json: data[path] ?? { items: [], data: [], agents: [] } })
  })
  const editor = page.getByRole('region', { name: '智能体详情', exact: true })
  const list = page.getByRole('complementary', { name: '智能体列表', exact: true })
  const modal = page.getByRole('dialog', { name: /^编辑智能体/ })
  const name = editor.getByLabel('智能体名称', { exact: true })
  const card = page.locator('.agent-card').filter({ hasText: agent.name }).locator('.info-card-name')
  const close = editor.getByRole('button', { name: '关闭智能体详情', exact: true })
  const discard = page.getByRole('dialog').filter({ hasText: '放弃智能体修改？' })
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await page.addInitScript(() => {
    window.agentPaneMotion = []
    document.addEventListener('transitionrun', ({ target, propertyName }) => {
      if (propertyName === 'opacity' && target.matches('.agent-inline-editor')) {
        window.agentPaneMotion.push(target.classList.contains('agent-pane-enter-active') ? 'enter' : 'leave')
      }
    })
  })
  await page.setViewportSize({ width: 1600, height: 1000 })
  await page.goto(origin + '/agent-manage?tab=agents')
  await card.press('Enter')
  await editor.waitFor()
  await page.waitForFunction(() => document.activeElement?.matches('.agent-modal-content.inline-mode'))
  await page.waitForFunction(() => window.agentPaneMotion.includes('enter'))
  check(await modal.count() === 0, '管理页应使用内嵌编辑')
  await list.locator('[aria-current="true"]').getByText(agent.name, { exact: true }).waitFor()
  await editor.getByRole('region', { name: '配置', exact: true }).waitFor()
  check(await editor.getByRole('heading', { name: '基本信息', exact: true }).count() === 0, '编辑表单直接展示基本字段')
  await page.waitForFunction(() => {
    const split = document.querySelector('.agent-manage-panel .manage-split')
    return split && !split.getAnimations({ subtree: true }).some(animation =>
      ['flex-basis', 'transform', 'opacity'].includes(animation.transitionProperty) && animation.playState === 'running'
    )
  })
  const editorBox = await editor.boundingBox()
  const listBox = await list.boundingBox()
  check(editorBox.x >= listBox.x + listBox.width - 1 && editorBox.width > listBox.width, '宽屏详情应在列表右侧')
  await page.locator('.agent-manage-panel').screenshot({ path: '/tmp/yuxi-inline-agent-1600.png', animations: 'disabled' })

  const secondRow = list.getByRole('button', { name: /第二个测试智能体/ })
  await name.fill('未保存的草稿')
  await secondRow.click()
  await secondReadStarted.promise
  check(await list.isVisible() && await editor.isVisible(), '读取下一智能体时应保留分栏')
  check(await name.inputValue() === '未保存的草稿', '读取期间应保留当前草稿')
  releaseSecondRead.resolve()
  await discard.getByRole('button', { name: '继续编辑' }).click()
  check(await name.inputValue() === '未保存的草稿', '拒绝放弃应保留草稿')
  await secondRow.click()
  await discard.getByRole('button', { name: '放弃修改' }).click()
  await editor.getByRole('heading', { name: second.name, exact: true }).waitFor()
  check(await name.inputValue() === second.name, '切换后应显示新对象字段')

  await name.fill('已保存的名称')
  await editor.getByRole('button', { name: /^保\s*存$/ }).click()
  await editor.getByRole('heading', { name: '已保存的名称', exact: true }).waitFor()
  await list.locator('[aria-current="true"]').getByText('已保存的名称', { exact: true }).waitFor()
  check(profileWrite?.slug === second.agent_id && profileWrite.payload.name === '已保存的名称', '保存应提交当前对象名称')
  const schedules = page.getByRole('navigation', { name: '智能体管理视图切换' }).getByRole('button', { name: '定时任务' })
  await name.fill('切换页面前的草稿')
  await schedules.click()
  await discard.getByRole('button', { name: '继续编辑' }).click()
  check(await name.inputValue() === '切换页面前的草稿', '拒绝切换应保留草稿')
  await schedules.click()
  await discard.getByRole('button', { name: '放弃修改' }).click()
  await page.getByRole('heading', { name: '定时任务', exact: true }).waitFor()
  await editor.waitFor({ state: 'hidden' })

  await page.setViewportSize({ width: 1024, height: 900 })
  await page.goto(origin + '/agent-manage?tab=agents&agent=layout-fixture&dark=1&expanded=1')
  await editor.waitFor()
  check(!await list.isVisible(), '窄屏详情应占满可用区')
  check(await editor.locator('.agent-modal-main').evaluate(el => el.scrollWidth <= el.clientWidth + 1), '窄屏正文横向溢出')
  await editor.screenshot({ path: '/tmp/yuxi-inline-agent-1024.png', animations: 'disabled' })
  await name.fill('很长的智能体名称'.repeat(16))
  const closeBox = await close.boundingBox()
  const narrowBox = await editor.boundingBox()
  check(closeBox && closeBox.x + closeBox.width <= narrowBox.x + narrowBox.width, '长名称应保留关闭按钮位置')
  await close.press('Enter')
  await discard.getByRole('button', { name: '放弃修改' }).click()
  await card.waitFor()
  await page.waitForFunction(() => window.agentPaneMotion.includes('enter') && window.agentPaneMotion.includes('leave'))
  await page.waitForFunction(() => document.activeElement?.matches('.agent-card[data-agent-id="layout-fixture"] .info-card-name'))
  await page.getByRole('button', { name: '新增智能体', exact: true }).click()
  const create = page.getByRole('dialog').filter({ has: page.getByRole('button', { name: '关闭创建弹窗', exact: true }) })
  await create.waitFor()
  await create.getByRole('button', { name: /取\s*消/ }).click()
  await create.waitFor({ state: 'hidden' })

  await page.emulateMedia({ reducedMotion: 'reduce' })
  await card.click()
  await editor.waitFor()
  check(await editor.evaluate(el => getComputedStyle(el).transitionDuration === '0s'), '减少动态效果时应取消详情过渡')
  const threshold = editor.locator('.config-item').filter({ hasText: '上下文摘要触发阈值 (K)' }).getByRole('spinbutton')
  await threshold.fill('512')
  const chatLink = page.getByRole('link', { name: '对话', exact: true })
  await chatLink.click()
  await discard.getByRole('button', { name: '继续编辑' }).click()
  check(await threshold.inputValue() === '512', '拒绝离开应保留运行配置草稿')
  await chatLink.click()
  await discard.getByRole('button', { name: '放弃修改' }).click()
  await page.locator('[contenteditable="true"]').waitFor()
  const chatThreshold = await page.evaluate(async () => {
    const { useAgentStore } = await import('/src/modules/agents/index.js')
    return useAgentStore().agentConfig.summary_threshold
  })
  check(chatThreshold === 256, '放弃的运行配置不能进入对话页')
  await page.locator('.agent-view [data-session-agent-picker] .config-dropdown-trigger').first().click()
  await page.getByRole('button', { name: '编辑智能体', exact: true }).click()
  await modal.waitFor()
  await modal.getByRole('region', { name: '配置', exact: true }).waitFor()
  check(await modal.getByRole('heading', { name: '基本信息', exact: true }).count() === 0, '编辑表单直接展示基本字段')
  await modal.getByRole('heading', { name: '专属 Skill', exact: true }).first().waitFor()
  check(await editor.count() === 0, '对话页应继续使用弹窗')
  check(await modal.locator('.agent-modal-main').evaluate(el => el.scrollWidth <= el.clientWidth + 1), '窄屏弹窗正文横向溢出')
  await modal.locator('.ant-modal-content').screenshot({ path: '/tmp/yuxi-chat-agent-modal-1024.png', animations: 'disabled' })
  await modal.locator('#agent-profile-name').fill('对话页编辑名称')
  await modal.getByRole('button', { name: /^保\s*存$/ }).click()
  await modal.waitFor({ state: 'hidden' })
  check(profileWrite?.slug === agent.agent_id && profileWrite.payload.name === '对话页编辑名称', '对话弹窗应保存当前智能体并关闭')
  await page.unrouteAll({ behavior: 'wait' })
  return { management: 'split and narrow', chat: 'modal', discardedAndSaved: true }
}
