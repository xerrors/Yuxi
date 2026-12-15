// 在独立浏览器中核对启动与授权的请求顺序，取消或启动失败不能登记设备。
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const submitted = []
  let state = 'paused'
  let status = 'not_authorized'
  let failStart = true
  const token = 'a'.repeat(64)
  const environment = () => ({
    scope: 'user',
    state,
    generation: state === 'not_created' ? 0 : 1,
    idle_timeout_seconds: 300,
    actions: state === 'running'
      ? { browser: { enabled: true, token }, rebuild: { enabled: true, token } }
      : { start: { enabled: true }, browser: { enabled: true } }
  })
  await page.addInitScript(() => {
    if (location.protocol.startsWith('http')) localStorage.setItem('user_token', 'browser-fixture')
  })
  await page.route('**/api/**', route => {
    const request = route.request()
    const path = request.url().slice(origin.length).split('?')[0]
    if (request.method() === 'POST') {
      if (path === '/api/user/sandbox/start') {
        submitted.push('start')
        if (failStart) return route.fulfill({ status: 409, json: { detail: '启动失败' } })
        state = 'running'
        return route.fulfill({ json: environment() })
      }
      if (path === '/api/devices/sandbox-browser/authorize') {
        const body = request.postDataJSON()
        submitted.push(body)
        status = 'authorized'
        return route.fulfill({ json: { status } })
      }
    }
    const fixtures = {
      '/api/auth/me': { id: 1, uid: 'fixture-user', username: '测试用户', role: 'user' },
      '/api/devices': { state: 'ready', devices: [] },
      '/api/devices/sandbox-browser': { status },
      '/api/user/agent-env': { env: {} },
      '/api/user/sandbox': environment(),
      '/api/knowledge/knowledge-bases/accessible': { knowledge_bases: [] },
      '/api/projects': []
    }
    return route.fulfill({ json: fixtures[path] ?? { items: [], data: [], capabilities: { features: { knowledge: false } } } })
  })
  const button = name => page.getByRole('button', { name, exact: true })
  const approve = name => page.getByRole('dialog').getByRole('button', { name }).click()
  try {
    await page.goto(origin + '/workspace?tab=devices')
    const wake = button('唤醒 VM 并授权')
    await wake.click()
    await page.getByRole('dialog').getByRole('button', { name: /取.*消/ }).click()
    await page.getByRole('dialog').waitFor({ state: 'hidden' })
    if (submitted.length) throw new Error('取消后仍提交了请求')
    await wake.click()
    const refreshed = page.waitForResponse(r => submitted.length > 0 && r.url() === origin + '/api/devices/sandbox-browser' && r.request().method() === 'GET')
    await approve('唤醒 VM 并授权')
    await (await refreshed).finished()
    if (submitted.join() !== 'start') throw new Error('启动失败后仍提交了授权')
    await page.getByRole('dialog').waitFor({ state: 'hidden' })
    failStart = false
    await wake.click()
    await approve('唤醒 VM 并授权')
    await page.getByRole('group', { name: '沙盒浏览器' }).getByText('已授权', { exact: true }).waitFor()
    if (JSON.stringify(submitted) !== JSON.stringify(['start', 'start', { browser_token: token }])) {
      throw new Error('授权必须使用启动成功后返回的同一实例')
    }
    state = 'not_created'
    status = 'not_authorized'
    await page.reload()
    await button('启动沙盒').click()
    await button('授权 aBridge 操作浏览器').waitFor()
    if (submitted.length !== 4 || submitted[3] !== 'start') throw new Error('单独启动沙盒不能登记设备')
    // 页面显示运行中，点击时刚好已休眠。确认前不得发起唤醒。
    state = 'paused'
    await button('授权 aBridge 操作浏览器').click()
    await page.getByRole('dialog').getByRole('button', { name: '唤醒 VM 并授权' }).waitFor()
    if (submitted.length !== 4) throw new Error('确认前已唤醒沙盒')
    await approve('唤醒 VM 并授权')
    await page.getByRole('group', { name: '沙盒浏览器' }).getByText('已授权', { exact: true }).waitFor()
    if (JSON.stringify(submitted.slice(4)) !== JSON.stringify(['start', { browser_token: token }])) {
      throw new Error('未根据最新的休眠状态执行唤醒和授权')
    }
    state = 'paused'
    await page.reload()
    await page.getByText('已授权，使用时自动唤醒').waitFor()
    if (submitted.length !== 6) throw new Error('查看已授权的休眠环境不应触发唤醒或登记')
    state = 'running'
    await page.reload()
    await page.getByRole('group', { name: '沙盒浏览器' }).getByText('已授权', { exact: true }).waitFor()
    await button('环境操作').click()
    await page.getByRole('menuitem', { name: '重新授权浏览器' }).click()
    const saved = page.waitForResponse(r => r.url() === origin + '/api/devices/sandbox-browser/authorize')
    await approve('确认授权')
    await saved
    if (JSON.stringify(submitted.slice(6)) !== JSON.stringify([{ browser_token: token }])) {
      throw new Error('修复绑定需要明确授权，运行中无需启动')
    }
  } finally {
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
