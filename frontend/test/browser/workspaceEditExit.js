// 在独立浏览器中验证个人文件保存冲突、取消离开与放弃修改。
async page => {
  const origin = new URL(page.url()).origin
  const file = { path: '/note.txt', name: 'note.txt', is_dir: false }
  const original = '原件内容'
  const draft = '本次编辑'
  await page.addInitScript(() => localStorage.setItem('user_token', 'workspace-fixture'))
  await page.route('**/api/**', route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/api/workspace/file' && request.method() === 'PUT') {
      return route.fulfill({ status: 409, json: { detail: '原件已变化' } })
    }
    const responses = {
      '/api/projects': [],
      '/api/devices': { devices: [] },
      '/api/auth/me': { id: 1, uid: 'workspace-fixture', username: '测试用户', role: 'user' },
      '/api/workspace/tree': { entries: [file] },
      '/api/workspace/open-file': { preview_type: 'text', content: original, revision: 'v1' },
      '/api/workspace/file': { preview_type: 'text', content: original, revision: 'v1' }
    }
    return route.fulfill({ json: responses[path] ?? { items: [], data: [], entries: [], knowledge_bases: [] } })
  })
  const button = name => page.getByRole('button', { name, exact: true })
  const input = page.getByRole('textbox', { name: '编辑文件内容' })
  await page.goto(origin + '/workspace?open=/note.txt')
  await button('编辑').click()
  await input.fill(draft)
  await Promise.all([
    page.waitForResponse(response => response.status() === 409),
    button('保存').click()
  ])
  for (const action of ['取消', '关闭预览', '概览', '设备与运行环境']) {
    await button(action).click()
    await button('继续编辑').click()
    if (await input.inputValue() !== draft) throw new Error('取消离开后应能继续编辑')
  }
  await button('设备与运行环境').click()
  await button('放弃并离开').click()
  await page.waitForURL('**/workspace?tab=devices')
  await page.goBack()
  await button('编辑').click()
  if (await input.inputValue() !== original) throw new Error('返回后不应恢复已放弃的草稿')
  await button('关闭预览').click()
  await input.waitFor({ state: 'detached' })
}
