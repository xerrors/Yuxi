// 从开发站点运行。拦截合成密码请求，不向真实账号提交测试密码。
// eslint-disable-next-line no-unused-vars -- playwright-cli 将文件作为函数执行。
async function verifyLoginPrefill(originalPage) {
  const origin = await originalPage.evaluate(() => location.origin)
  const context = await originalPage.context().browser().newContext()
  const page = await context.newPage()
  const sent = []
  await page.route('**/api/auth/token', route => {
    sent.push(route.request().postData())
    return route.fulfill({ status: 401, json: { detail: '用户名或密码错误' } })
  })
  try {
    const entry = origin + '/auth/local-link#account=guest_fixture&password=pass%2B%26%23'
    await page.goto(entry)
    const account = page.getByPlaceholder('UID或手机号')
    const password = page.locator('input[type=password]')
    await page.waitForLoadState('networkidle')
    if (page.url() !== origin + '/login' || await account.inputValue() !== 'guest_fixture' ||
        await password.inputValue() !== 'pass+&#' || sent.length) throw Error('预填或手动提交边界错误')

    await password.fill('edited-fixture')
    const consent = page.getByRole('checkbox')
    if (await consent.count()) await consent.check()
    await page.getByRole('button', { name: '登录', exact: true }).click()
    await page.locator('.ant-message-error').waitFor()
    if (sent.length !== 1 || !sent[0].includes('edited-fixture')) throw Error('提交未使用修改后的密码')

    await page.reload()
    if (await account.inputValue() || await password.inputValue() || sent.length !== 1) throw Error('刷新恢复了凭据')
    await page.route('**/api/auth/me', route => route.fulfill({ json: { id: 30, uid: 'previous_fixture', role: 'user' } }))
    await page.evaluate(() => localStorage.setItem('user_token', 'session-fixture'))
    await page.goto(entry)
    await account.waitFor()
    if (await account.inputValue() !== 'guest_fixture' || sent.length !== 1 ||
        await page.evaluate(() => localStorage.getItem('user_token')) !== 'session-fixture') {
      throw Error('打开链接时未显示表单或替换了已有会话')
    }
    return '已验证预填、手动编辑提交、刷新和已有会话'
  } finally {
    await context.close()
  }
}
