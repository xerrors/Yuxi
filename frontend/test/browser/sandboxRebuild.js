// 在独立浏览器中验证确认框不能因后台刷新而改为重建另一个环境。
async page => {
  const origin = new URL(page.url()).origin
  const submitted = []
  let generation = 1
  await page.addInitScript(() => {
    if (location.protocol.startsWith('http')) localStorage.setItem('user_token', 'sandbox-browser-fixture')
  })
  await page.route('**/api/**', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (request.method() === 'POST' && path === '/api/user/sandbox/rebuild') {
      submitted.push(request.postDataJSON().rebuild_token)
      return route.fulfill({ status: 409, json: { detail: '运行环境已更新' } })
    }
    if (request.method() !== 'GET') return route.fulfill({ status: 405 })
    const fixtures = {
      '/api/auth/me': { id: 1, uid: 'sandbox-fixture-user', username: '测试用户', role: 'user' },
      '/api/devices': { state: 'not_configured', devices: [] },
      '/api/devices/sandbox-browser': { status: 'unavailable' },
      '/api/knowledge/knowledge-bases/accessible': { knowledge_bases: [] },
      '/api/user/agent-env': { env: {} },
      '/api/user/sandbox': {
        scope: 'user', state: 'running', busy: false, generation,
        actions: {
          rebuild: { enabled: true, token: generation === 1 ? 'a'.repeat(64) : 'b'.repeat(64) },
          disk_usage: { enabled: true },
          browser: { enabled: true }
        },
        idle_timeout_seconds: 300
      },
      '/api/projects': []
    }
    return route.fulfill({ json: fixtures[path] ?? { items: [], data: [], capabilities: { features: { knowledge: false } } } })
  })
  try {
    await page.clock.install()
    await page.goto(origin + '/workspace?tab=devices')
    await page.getByRole('button', { name: '环境操作' }).click()
    await page.getByRole('menuitem', { name: '重建环境' }).click()
    const confirm = page.getByRole('button', { name: '确认重建' })
    await confirm.waitFor()

    // 另一个标签页刚重建成功，等当前页的下一次自动刷新收到新环境。
    generation++
    const updated = page.waitForResponse(response => response.url() === origin + '/api/devices/sandbox-browser')
    await page.clock.fastForward(16000)
    await (await updated).finished()
    const refreshed = page.waitForResponse(response => response.url() === origin + '/api/user/sandbox')
    await confirm.click()
    await (await refreshed).finished()
    if (submitted.length !== 1 || submitted[0] !== 'a'.repeat(64)) {
      throw new Error('重建请求必须携带打开确认框时的原环境标识')
    }
  } finally {
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
