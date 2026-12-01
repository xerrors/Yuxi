// 仅在浏览器 HTTP 边界提供合成结果，验证个人空间路由及合页中的设备与沙盒操作。
// playwright-cli -s=yuxi-devices run-code --filename=frontend/test/browser/deviceSettings.js
// prettier-ignore
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const screenshotDir = '.playwright-cli'
  const devices = [
    { id: 'fixture-computer', name: '研发工作站 · Mac Studio（本地构建与集成测试）', kind: 'computer', platform: 'macOS', status: 'online', paused: false },
    { id: 'fixture-browser', name: '办公浏览器', kind: 'browser', status: 'offline', paused: false },
    { id: 'fixture-paused', name: '临时工作站', kind: 'computer', platform: 'Windows 11', status: 'online', paused: true },
    { id: 'fixture-android', name: 'Android 测试设备', kind: 'computer', platform: 'Android 15', status: 'online', paused: false },
    { id: 'fixture-linux', name: 'Linux 工作站', kind: 'computer', platform: 'linux', status: 'offline', paused: false }
  ]
  const managedBrowserLabel = '允许 APP 终端用户使用托管浏览器'
  const option = { key: 'abridge_options', name: '设备管理', description: 'aBridge 实例连接；个人设备权限仍由 aBridge 管理。', value: {}, effective_value: { allow_shadow_managed_browser: false }, params: { fields: [
    { key: 'url', label: '服务 URL', environment: 'ABRIDGE_URL', help: '留空读取 ABRIDGE_URL。请填写不带账号、路径、查询和片段的 HTTP(S) 服务根地址。全局管理请进入 aBridge。' },
    { key: 'allow_shadow_managed_browser', label: managedBrowserLabel, type: 'boolean', default: false, help: '允许 APP 终端用户通过 Agents Public API 启动 Cube 浏览器并通过 aBridge 插件使用它。' }
  ] } }
  let mode = 'loading', overviewReads = 0, configReads = 0, releaseLoading
  let environmentReads = 0, browserReads = 0, browserStatus = 'ready', backend = 'cube'
  let pendingEnvironmentRead, releaseRebuild, rebuildRequests = 0, generation = 1, role = 'user'
  const rebuildResponse = new Promise(resolve => { releaseRebuild = resolve })
  await page.addInitScript(() => {
    localStorage.setItem('user_token', 'device-browser-fixture')
    localStorage.setItem('chat-ui-store', JSON.stringify({ sidebarCollapsed: true }))
  })
  const saves = [], evidence = []
  await page.route('**/api/**', async route => {
    const path = '/' + route.request().url().split('/').slice(3).join('/').split('?')[0]
    const respond = body => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/me') return respond({ id: 'fixture-user', uid: 'fixture-user', username: '测试用户', role })
    if (path === '/api/workspace/recent-files') return respond({ entries: [{ name: '草稿.txt', path: '/草稿.txt', opened_at: '2026-11-29T00:00:00Z' }] })
    if (path === '/api/workspace/tree') return respond({ entries: [] })
    if (path === '/api/user/agent-env') return respond({ env: { PROJECT_REGION: 'local', MODEL_ENDPOINT: 'https://model.example', SERVICE_TOKEN: 'fixture-value' }, updated_at: 'v1' })
    if (path === '/api/workspace/open-file') return route.fulfill({ contentType: 'text/plain', body: '已保存内容' })
    if (path === '/api/agent/artifacts/recent') return respond({ items: [] })
    if (path === '/api/workspace/usage') return respond({ used_bytes: 228 * 1024 ** 2, limit_bytes: 10 * 1024 ** 3, measured_at: '2026-11-29T00:00:00Z' })
    if (path === '/api/knowledge/knowledge-bases/accessible') return respond({ knowledge_bases: [] })
    if (path === '/api/agent') return respond({ agents: [] })
    if (path === '/api/system/tools') return respond({ data: [] })
    if (path === '/api/v1/agents/sessions') return respond({ data: [], has_more: false })
    if (path === '/api/projects') return respond([])
    if (path === '/api/system/info') return respond({ success: true, data: { branding: { name: 'Yuxi', logo: '/favicon.svg' } } })
    if (path === '/api/devices') {
      if (mode === 'loading') await new Promise(resolve => { releaseLoading = resolve })
      if (mode === 'error') return route.fulfill({ status: 502, contentType: 'application/json', body: JSON.stringify({ detail: { code: 'abridge_unavailable', message: '设备服务暂时不可用，请重试' } }) })
      return respond({ state: mode === 'login_required' ? mode : 'ready', configured: true, management_url: 'https://bridge.example/api/auth/oidc/login', devices: mode === 'empty' ? [] : devices })
    }
    if (path === '/api/user/sandbox/rebuild') {
      rebuildRequests++
      await rebuildResponse
      generation++
      browserStatus = 'ready'
      return respond({ backend, state: 'running', generation, active_runs: [] })
    }
    if (path === '/api/user/sandbox') {
      environmentReads++
      if (pendingEnvironmentRead) await pendingEnvironmentRead
      return respond({ backend, state: backend === 'cube' ? 'running' : 'not_created', generation, active_runs: [] })
    }
    if (path === '/api/devices/sandbox-browser') {
      check(route.request().method() === 'GET', '查看设备或运行环境不应触发连接')
      browserReads++
      return respond({ status: browserStatus })
    }
    if (path === '/api/system/config/options') { configReads++; return respond({ options: [option] }) }
    if (path === '/api/system/config/options/abridge_options') {
      const value = route.request().postDataJSON().value
      saves.push(value)
      Object.assign(option.value, value)
      Object.assign(option.effective_value, value)
      return respond({ option })
    }
    if (path === '/api/devices/overview') { overviewReads++; throw new Error('Yuxi 不应读取全局概况') }
    return respond({})
  })
  const panel = page.locator('.device-settings')
  const sandbox = page.locator('.sandbox-settings')
  const openDevices = page.getByRole('button', { name: '设备与运行环境', exact: true })
  const setTheme = theme => page.evaluate(async value => {
    const { useThemeStore } = await import('/src/shared/model/theme.js')
    useThemeStore().setTheme(value)
  }, theme)
  const shot = async name => { if (!name.includes('loading')) await page.waitForFunction(() => !document.querySelector('.device-settings .ant-spin-blur')); const path = `${screenshotDir}/${name}.png`; await page.screenshot({ path, animations: 'disabled' }); evidence.push(path) }
  await page.setViewportSize({ width: 1440, height: 1080 })
  await page.goto(`${origin}/workspace`)
  await page.getByRole('heading', { name: '空间概览' }).waitFor()
  check(environmentReads === 0 && browserReads === 0 && !releaseLoading, '查看概览时不应加载设备与运行环境')
  await openDevices.press('Enter')
  await page.waitForURL('**/workspace?tab=devices')
  await page.getByRole('heading', { name: '设备与运行环境' }).waitFor()
  await sandbox.getByText('已连接到 aBridge').waitFor()
  check(await openDevices.getAttribute('aria-current') === 'page', '侧栏未标记当前页')
  await page.waitForFunction(() => document.activeElement?.classList.contains('workspace-devices'))
  await page.keyboard.press('Tab')
  check(await sandbox.getByRole('button', { name: '刷新环境状态' }).evaluate(button => document.activeElement === button), '键盘下一步应进入页面操作')
  await panel.getByRole('status', { name: '正在加载设备' }).waitFor()
  await shot('yuxi-devices-initial-loading-light-1440')
  await page.setViewportSize({ width: 1024, height: 1024 })
  await setTheme('dark')
  await shot('yuxi-devices-initial-loading-dark-1024')
  mode = 'ready'; releaseLoading()
  await page.setViewportSize({ width: 1440, height: 810 })
  await setTheme('light')
  await panel.getByText(devices[0].name, { exact: true }).waitFor()
  for (const label of ['macOS · 电脑', 'Chrome · 浏览器', 'Windows · 电脑', 'Android · 设备', 'Linux · 电脑']) await panel.getByRole('img', { name: label, exact: true }).waitFor()
  check(await panel.locator('.device-icon').count() === 5, '设备行缺少平台或通用图标')
  const platformIcons = panel.locator('img.device-icon')
  check(await platformIcons.count() === 5, '设备行缺少平台 SVG')
  await platformIcons.evaluateAll(images => Promise.all(images.map(image => image.decode())))
  check(configReads === 0 && overviewReads === 0, '普通用户读取了管理员数据')
  const top = await sandbox.boundingBox()
  const details = await panel.boundingBox()
  check(top.y + top.height < details.y && top.x === details.x && top.width === details.width, '运行环境与设备列表应在同一列对齐')
  check(await panel.getByRole('button', { name: '实例配置' }).count() === 0, '普通用户看到了实例配置')
  check(await panel.getByRole('link', { name: '进入 aBridge' }).getAttribute('rel') === 'noopener noreferrer', '外部管理链接缺少隔离')
  const layouts = async () => page.locator('.device-settings, .agent-env-settings').evaluateAll(columns =>
    columns.map(column => {
      const { x, y } = column.getBoundingClientRect()
      return { x, y, scrollWidth: column.scrollWidth, width: column.clientWidth }
    }))
  let [deviceColumn, envColumn] = await layouts()
  check(deviceColumn.x < envColumn.x && Math.abs((await page.locator('.agent-env-settings').boundingBox()).y - top.y) < 1, '宽屏环境变量应与运行环境顶部对齐')
  const dividedRows = await panel.locator('.device-list > li').evaluateAll(rows => rows.every((row, index) => {
    const style = getComputedStyle(row)
    return style.borderLeftWidth === '0px' && style.borderRadius === '0px' && (!index || parseFloat(style.borderTopWidth) > 0)
  }))
  check(dividedRows, '设备行之间应使用分隔线')
  await page.getByText('PROJECT_REGION', { exact: true }).waitFor()
  await shot('yuxi-devices-user-light-1440')
  await setTheme('dark')
  await shot('yuxi-devices-user-dark-1440')
  await setTheme('light')
  const userMenu = page.locator('.user-info-dropdown')
  await userMenu.click()
  await page.getByText('设置', { exact: true }).click()
  const settings = page.getByRole('dialog')
  await settings.getByRole('button', { name: '账户设置' }).filter({ visible: true }).waitFor()
  check(await settings.getByRole('button', { name: /设备管理|运行环境/ }).count() === 0, '设置弹窗仍有旧入口')
  await settings.getByRole('button', { name: '关闭设置' }).click()
  mode = 'loading'
  await panel.getByRole('button', { name: '刷新设备' }).click()
  await panel.locator('.device-actions .ant-btn-loading').waitFor()
  check(await panel.getByText(devices[0].name, { exact: true }).isVisible(), '刷新时设备列表消失')
  check(await panel.getByRole('link', { name: '进入 aBridge' }).isVisible(), '刷新时管理入口消失')
  check(await panel.locator('.device-skeleton').count() === 0, '刷新时用骨架覆盖了已有设备')
  await shot('yuxi-devices-loading-1440')
  mode = 'error'; releaseLoading()
  await panel.getByRole('alert').filter({ hasText: '设备服务暂时不可用' }).waitFor()
  check(await panel.getByText(devices[0].name, { exact: true }).count() === 0, '错误时保留了过期设备列表')
  await shot('yuxi-devices-error-1440')
  mode = 'empty'
  await panel.getByRole('button', { name: /重\s*试/ }).click()
  await panel.getByText('暂无授权设备').waitFor()
  await page.setViewportSize({ width: 1024, height: 1024 })
  await setTheme('dark')
  mode = 'ready'
  await panel.getByRole('button', { name: '刷新设备' }).click()
  await panel.getByRole('img', { name: 'Android · 设备', exact: true }).waitFor()
  await shot('yuxi-devices-platforms-dark-1024')
  check(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), '平台设备列表导致横向溢出')
  mode = 'empty'
  await panel.getByRole('button', { name: '刷新设备' }).click()
  await panel.getByText('暂无授权设备').waitFor()
  await shot('yuxi-devices-empty-dark-1024')
  check(await openDevices.isVisible(), '窄屏导航缺少设备与运行环境')
  ;[deviceColumn, envColumn] = await layouts()
  check(deviceColumn.x === envColumn.x && deviceColumn.y < envColumn.y, '窄屏设备和运行环境未纵向排列')
  check(deviceColumn.scrollWidth <= deviceColumn.width && envColumn.scrollWidth <= envColumn.width, '窄屏卡片出现横向溢出')
  mode = 'login_required'
  await panel.getByRole('button', { name: '刷新设备' }).click()
  await panel.getByRole('alert').filter({ hasText: /确认对 Yuxi 的连接授权后刷新设备。首次登录或重新授权时，默认授权本人全部设备与能力/ }).waitFor()
  await panel.getByRole('heading', { name: '我的设备' }).waitFor()
  await page.clock.install()
  await sandbox.getByText('已连接到 aBridge').waitFor()
  await shot('yuxi-devices-sandbox-connected-dark-1024')
  const more = sandbox.getByRole('button', { name: '环境操作' })
  await more.click()
  const rebuild = page.getByRole('menuitem', { name: '重建环境' })
  await rebuild.waitFor()
  await page.goBack()
  await rebuild.waitFor({ state: 'hidden' })
  await page.goForward()
  await more.click()
  await rebuild.click()
  const confirmation = page.getByText('确认重建运行环境', { exact: true })
  await confirmation.waitFor()
  await page.goBack()
  await confirmation.waitFor({ state: 'hidden' })
  await page.goForward()
  await more.waitFor()
  await page.getByRole('button', { name: '添加变量' }).click()
  await page.getByRole('textbox', { name: '变量名' }).fill('DRAFT')
  await sandbox.getByRole('button', { name: '环境操作' }).click()
  let releaseEnvironment
  pendingEnvironmentRead = new Promise(resolve => { releaseEnvironment = resolve })
  const pendingCheck = page.waitForRequest('**/api/user/sandbox')
  await page.getByRole('menuitem', { name: '重建环境' }).click()
  await pendingCheck
  await page.getByRole('button', { name: '概览', exact: true }).click()
  await page.getByRole('heading', { name: '空间概览' }).waitFor()
  await sandbox.waitFor({ state: 'hidden' })
  const readsBeforeHide = [environmentReads, browserReads]
  const finalResponse = page.waitForResponse('**/api/user/sandbox')
  releaseEnvironment()
  pendingEnvironmentRead = null
  await finalResponse
  await page.clock.fastForward(31000)
  check(await page.getByText('确认重建运行环境', { exact: true }).count() === 0, '已离开运行环境，不应再弹出重建确认')
  check(environmentReads === readsBeforeHide[0] && browserReads === readsBeforeHide[1], '隐藏的运行环境仍在自动查询状态')
  browserStatus = 'offline'
  await page.goBack()
  await page.waitForURL('**/workspace?tab=devices')
  await sandbox.getByText('已离线', { exact: true }).waitFor()
  check(environmentReads === readsBeforeHide[0] + 1 && browserReads === readsBeforeHide[1] + 1, '返回后应读取一次最新状态')
  check(await page.getByRole('textbox', { name: '变量名' }).inputValue() === 'DRAFT', '浏览个人空间其他内容时应保留环境变量草稿')
  mode = 'ready'
  devices.push({ id: 'cube-browser', name: 'Cube 浏览器', kind: 'browser', status: 'online', paused: false })
  await panel.getByRole('button', { name: '刷新设备' }).click()
  await panel.getByRole('list', { name: '我的设备' }).getByText('Cube 浏览器', { exact: true }).waitFor()
  check(browserReads === readsBeforeHide[1] + 1, '刷新设备只读取 aBridge 的授权列表')
  check(rebuildRequests === 0, '离开确认框不应提交重建')
  await more.click()
  await rebuild.click()
  const rebuildSent = page.waitForRequest('**/api/user/sandbox/rebuild')
  await page.getByRole('button', { name: '确认重建', exact: true }).click()
  await rebuildSent
  await page.goForward()
  await sandbox.waitFor({ state: 'hidden' })
  const completedRebuild = page.waitForResponse('**/api/user/sandbox/rebuild')
  const beforeRebuildResult = browserReads
  releaseRebuild()
  await completedRebuild
  await page.getByText('运行环境重建完成', { exact: true }).waitFor()
  await page.clock.fastForward(31000)
  check(browserReads === beforeRebuildResult, '隐藏页收到重建结果时不应查询新一代浏览器')
  await page.goBack()
  await sandbox.getByText('已连接到 aBridge', { exact: true }).waitFor()
  check(browserReads === beforeRebuildResult + 1, '返回后才读取新一代浏览器状态')
  backend = 'container'
  await sandbox.getByRole('button', { name: '刷新环境状态' }).click()
  await sandbox.getByTitle('每个任务独立临时环境，任务结束后销毁').first().waitFor()
  check(browserReads === beforeRebuildResult + 1, '临时环境不应查询沙盒浏览器')
  mode = 'ready'
  await page.getByRole('button', { name: '概览', exact: true }).click()
  await page.getByText('草稿.txt', { exact: true }).click()
  await page.getByRole('button', { name: '编辑', exact: true }).click()
  const fileDraft = page.getByRole('textbox', { name: '编辑文件内容' })
  await fileDraft.fill('未保存内容')
  await openDevices.click()
  await fileDraft.waitFor({ state: 'hidden' })
  await page.goBack()
  await fileDraft.waitFor()
  check(await fileDraft.inputValue() === '未保存内容', '浏览器返回后文件草稿丢失')
  role = 'superadmin'
  await page.goto(`${origin}/workspace/?tab=devices`)
  await setTheme('dark')
  const edit = panel.getByRole('button', { name: '实例配置' })
  await edit.waitFor()
  check(configReads === 0 && await edit.getAttribute('aria-expanded') === 'false', '合页默认不展开或读取实例配置')
  check(await panel.getByRole('textbox', { name: '服务 URL' }).count() === 0, '收起时不显示配置输入框')
  const managedBrowser = panel.getByRole('combobox', { name: managedBrowserLabel })
  const selectedPermission = panel.locator('.ant-select-selection-item')
  const openPermissionMenu = () => managedBrowser.press('ArrowDown')
  const permissionMenu = page.locator('.ant-select-dropdown:visible')
  const allowOption = permissionMenu.getByTitle('允许', { exact: true })
  const denyOption = permissionMenu.getByTitle('不允许', { exact: true })
  await edit.click()
  await managedBrowser.waitFor()
  check(overviewReads === 0 && await panel.getByRole('heading', { name: '全局概况' }).count() === 0, '不应展示设备全局概况')
  check(await panel.getByRole('textbox', { name: '管理员 Token' }).count() === 0, '按需加载的表单不应暴露管理员凭据')
  await openPermissionMenu()
  await allowOption.click({ trial: true })
  await denyOption.waitFor()
  await shot('yuxi-devices-admin-dropdown-dark-1024')
  await allowOption.click()
  check(await selectedPermission.textContent() === '允许' && saves.length === 0, '选项应只更新草稿')
  await edit.click()
  await managedBrowser.waitFor({ state: 'hidden' })
  await edit.click()
  check(await selectedPermission.textContent() === '允许' && configReads === 1, '收起再展开应保留草稿')
  await panel.getByRole('button', { name: /^取\s*消$/ }).click()
  check(await managedBrowser.count() === 0 && saves.length === 0, '取消应收起配置并丢弃草稿')
  await page.setViewportSize({ width: 1440, height: 1080 })
  await setTheme('light')
  await edit.click()
  await managedBrowser.waitFor()
  check(await selectedPermission.textContent() === '不允许', '取消后重新打开应显示已保存值')
  await panel.getByRole('textbox', { name: '服务 URL' }).fill('https://bridge.example')
  await openPermissionMenu()
  await allowOption.click({ trial: true })
  await shot('yuxi-devices-admin-dropdown-light-1440')
  await allowOption.click()
  await panel.getByRole('button', { name: /^保\s*存$/ }).press('Enter')
  await managedBrowser.waitFor({ state: 'hidden' })
  check(await edit.evaluate(el => el === document.activeElement), '保存后键盘焦点应回到实例配置')
  check(saves.length === 1 && saves[0].url === 'https://bridge.example' && !('admin_token' in saves[0]), '保存地址修改了未编辑的凭据')
  check(saves[0].allow_shadow_managed_browser === true, '保存后应展示生效值，并提交布尔值 true')
  await shot('yuxi-devices-admin-light-1440')
  await edit.click()
  await managedBrowser.waitFor()
  check(await selectedPermission.textContent() === '允许', '再次展开应读取已生效的授权')
  await openPermissionMenu()
  await denyOption.click()
  await panel.getByRole('button', { name: /^保\s*存$/ }).click()
  await managedBrowser.waitFor({ state: 'hidden' })
  check(saves.length === 2 && saves[1].allow_shadow_managed_browser === false, '取消授权应提交布尔值 false')
  await page.setViewportSize({ width: 1024, height: 900 })
  await shot('yuxi-devices-platforms-light-1024')
  await page.setViewportSize({ width: 1024, height: 1024 })
  await setTheme('dark')
  await shot('yuxi-devices-admin-dark-1024')
  // 768px 专门复现实例配置表单在展开侧栏后切成纵向字段的布局。
  await page.setViewportSize({ width: 768, height: 1024 })
  await page.getByRole('button', { name: '展开侧边栏' }).click()
  await edit.click()
  await managedBrowser.waitFor()
  check(await selectedPermission.textContent() === '不允许', '重新打开应读取到已撤销的授权')
  const fields = panel.locator('.settings-service-fields')
  const [firstField, secondField] = await fields.locator('.settings-service-field').evaluateAll(elements =>
    elements.map(element => ({ x: element.offsetLeft, y: element.offsetTop })))
  check(firstField.x === secondField.x && firstField.y < secondField.y, '侧栏展开后，窄屏实例配置需纵向排列')
  ;[deviceColumn, envColumn] = await layouts()
  check(deviceColumn.scrollWidth <= deviceColumn.width && envColumn.scrollWidth <= envColumn.width, '展开侧栏后合页横向溢出')
  check(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), '设备设置导致页面横向溢出')
  await page.setViewportSize({ width: 1024, height: 1024 })
  await openPermissionMenu()
  await permissionMenu.waitFor()
  const allFiles = page.getByRole('navigation', { name: '资源位置' }).getByRole('button', { name: '全部文件', exact: true })
  await allFiles.click()
  await page.waitForURL('**/workspace/')
  await permissionMenu.waitFor({ state: 'hidden' })
  await page.locator('.workspace-file-list').waitFor()
  check(await allFiles.getAttribute('aria-current') === 'page', '带尾斜杠的设备页应正常返回全部文件')
  check(rebuildRequests === 1, '只有显式确认可以提交重建')
  return { passed: true, configReads, overviewReads, screenshots: evidence }
}
