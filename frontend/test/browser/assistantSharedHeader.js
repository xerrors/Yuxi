// 5173 的真实助理实例，验证助理选项中的事项和计划任务侧栏入口。
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const header = page.locator('.workspace-header:visible')
  const openSidebar = header.getByRole('button', { name: '打开侧边栏', exact: true })
  const options = header.getByRole('button', { name: '助理选项', exact: true })

  await page.setViewportSize({ width: 1440, height: 950 })
  await page.goto(origin + '/assistant')
  await openSidebar.waitFor()
  if (await page.getByRole('navigation', { name: '智能体管理视图切换' }).count()) {
    throw new Error('助理页不应再显示专家智能体、计划任务和事项顶层切换栏')
  }

  await options.click()
  await page.getByRole('region', { name: '计划任务建议', exact: true }).waitFor()
  await page.getByRole('button', { name: '使用日报建议', exact: true }).click()
  const draft = page.getByRole('textbox', { name: '向助理发送消息，@ 引用资源', exact: true })
  await draft.filter({ hasText: /日报.*确认后再创建计划/ }).waitFor()

  await options.click()
  await page.getByRole('button', { name: '事项', exact: true }).click()
  await page.getByRole('tab', { name: '事项', exact: true }).waitFor()
  if (!await page.getByRole('region', { name: '事项', exact: true }).count()) {
    throw new Error('事项应在助理侧边栏展开')
  }

  await options.click()
  await page.getByRole('button', { name: '计划任务', exact: true }).click()
  await page.getByRole('tab', { name: '计划任务', exact: true }).waitFor()
  await page.getByRole('region', { name: '助理计划任务', exact: true }).waitFor()
}
