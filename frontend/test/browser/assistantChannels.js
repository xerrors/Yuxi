// 使用已登录的助理页面，仅在浏览器模拟配对状态变化，不访问实际渠道。
async page => {
  const endpoint = '**/api/assistant/channels**'
  let paired = false
  const respond = route => route.fulfill({
    json: { channels: [{ provider: 'feishu', account: 'cli_test', status: 'connected', paired }] }
  })
  await page.route(endpoint, respond)
  try {
    await page.goto(new URL('/assistant', page.url()).href)
    const channels = page.getByRole('button', { name: '消息渠道' })
    if (!await channels.isVisible()) await page.getByRole('button', { name: '助理选项' }).first().click()
    await channels.click()
    const dialog = page.getByRole('dialog', { name: '消息渠道' })
    const pair = dialog.getByRole('button', { name: '生成配对码' })
    await pair.focus()
    paired = true
    await pair.waitFor({ state: 'detached', timeout: 10000 })
    if (!await dialog.isVisible()) throw new Error('配对完成意外关闭了渠道设置')
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden', timeout: 2000 })
  } finally {
    await page.unroute(endpoint, respond)
  }
}
