// 在独立浏览器验证批量删除的确认与身份边界，DELETE 均由本地夹具应答。
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const current = { id: 101, uid: 'fixture-self', username: '当前用户', role: 'superadmin' }
  const members = [
    { id: 201, uid: 'fixture-first', username: '示例甲', role: 'user' },
    { id: 202, uid: 'fixture-next', username: '示例乙', role: 'user' }
  ]
  const requests = []
  const started = Promise.withResolvers()
  const release = Promise.withResolvers()
  await page.addInitScript(() => {
    if (!['http:', 'https:'].includes(location.protocol)) return
    localStorage.setItem('user_token', 'batch-delete-fixture')
  })
  await page.route('**/api/**', async route => {
    const request = route.request()
    const pathname = request.url().slice(origin.length).split('?')[0]
    if (request.method() === 'DELETE') {
      requests.push(pathname)
      started.resolve(pathname)
      await release.promise
      return route.fulfill({ json: { success: true } })
    }
    if (request.method() !== 'GET') return route.fulfill({ status: 405, json: {} })
    const fixtures = {
      '/api/auth/me': current,
      '/api/auth/users/page': { items: [current, ...members], total: 3 },
      '/api/departments': [{ id: 1, name: '默认部门', user_count: 3 }],
      '/api/projects': []
    }
    return route.fulfill({ json: fixtures[pathname] ?? { items: [], data: [], capabilities: { features: { knowledge: false } } } })
  })
  try {
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto(origin + '/system-manage?tab=users')
    const checkbox = name => page.getByRole('checkbox', { name: '选择用户 ' + name, exact: true })
    await checkbox(current.username).waitFor()
    check(await checkbox(current.username).isDisabled(), '当前账号可被批量删除')
    for (const member of members) await checkbox(member.username).check()

    const batch = page.getByRole('button', { name: '批量删除 (2)', exact: true })
    const dialog = page.locator('.ant-modal-confirm:visible')
    await batch.press('Enter')
    await page.waitForFunction(() => document.activeElement?.textContent.replace(/\s/g, '') === '取消')
    await page.keyboard.press('Enter')
    await dialog.waitFor({ state: 'hidden' })
    check(requests.length === 0, '默认取消仍发送了删除请求')

    await batch.press('Enter')
    const [first] = await Promise.all([
      started.promise,
      dialog.getByRole('button', { name: /^删\s*除$/ }).press('Enter')
    ])
    check(first === '/api/auth/users/201' && requests.length === 1, '首项完成前已提交其他删除')
    await page.evaluate(async () => {
      const { useUserStore } = await import('/src/modules/identity/model/user.js')
      useUserStore().token = 'replacement-session-fixture'
    })
    release.resolve()
    await dialog.waitFor({ state: 'hidden' })
    await batch.waitFor({ state: 'hidden' })
    check(requests.join() === '/api/auth/users/201', '更换身份后仍在删除原选中用户')
  } finally {
    release.resolve()
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
