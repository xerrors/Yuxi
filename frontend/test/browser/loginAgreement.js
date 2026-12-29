// 在未登录的浏览器中运行。拦截登录请求，避免测试触发真实账号的失败计数。
async page => {
  const origin = new URL(page.url()).origin
  const footer = {
    user_agreement_url: 'https://example.com/terms',
    privacy_policy_url: 'https://example.com/privacy'
  }
  let submissions = 0
  await page.route('**/api/system/info', route =>
    route.fulfill({ json: { success: true, data: { footer } } })
  )
  await page.route('**/api/auth/check-first-run', route =>
    route.fulfill({ json: { first_run: false } })
  )
  await page.route('**/api/auth/token', route => {
    submissions++
    return route.fulfill({ status: 401, json: { detail: '测试登录失败' } })
  })
  try {
    await page.goto(origin + '/login')
    const consent = page.getByRole('checkbox')
    const login = page.getByRole('button', { name: /^登\s*录$/ })
    const dialog = page.getByRole('dialog')
    await page.getByLabel('登录账号').fill('agreement_test')
    await page.getByLabel('密码').fill('fixture-only')
    await login.click()
    await dialog.waitFor()
    await dialog.getByRole('button', { name: /取\s*消/ }).click()
    await dialog.waitFor({ state: 'hidden' })
    if (submissions || await consent.isChecked()) throw new Error('取消后不能提交或勾选协议')

    await login.click()
    const response = page.waitForResponse(origin + '/api/auth/token')
    await dialog.getByRole('button', { name: '同意并登录' }).click()
    await response
    await dialog.waitFor({ state: 'hidden' })
    if (submissions !== 1 || !await consent.isChecked()) throw new Error('同意后应勾选协议并登录一次')
  } finally {
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'wait' })
  }
}
