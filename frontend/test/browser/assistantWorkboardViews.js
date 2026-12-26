// 使用已登录的独立浏览器会话，在浏览器内提供关联记录，不写入个人工作区。
async page => {
  const origin = page.url().split('/').slice(0, 3).join('/')
  const timezone = 'Asia/Shanghai'
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: timezone }).format(new Date())
  const at = today + 'T09:00:00+08:00'
  const text = '已核对发车时间。'
  const tasks = [
    { id: 'venue', title: '选择分享会场地', status: 'todo', owner: 'user', due: today,
      path: 'agents/assistant/tasks/venue.md', description: '先确认参会人数和场地预算。',
      body: '## 事项正文\n\n确认场地后通知参会者。', next: '确认场地', resources: [],
      timeline: [{ line: 1, at, text: '已整理场地需求。', sources: [], resources: [] }] },
    { id: 'train', title: '确认出差车次', status: 'doing', due: today, path: 'agents/assistant/tasks/train.md',
      resources: [{ type: 'task', ref: 'task:venue', title: '选择分享会场地' }],
      timeline: [{ line: 8, at, text, sources: [], resources: [] }] },
    { id: 'done', title: '已完成的资料归档', status: 'done', owner: 'assistant', due: today,
      path: 'agents/assistant/tasks/done.md', description: '资料已归档。', next: '', progress: '已完成归档', resources: [],
      timeline: [{ line: 12, at, text: '资料已归档。', sources: [], resources: [] }] }
  ]
  const activity = [{ kind: 'task', id: 'train', title: tasks[1].title, at, text, line: 8 }]
  const workboard = route => route.fulfill({ json: {
    timezone, tasks, activity, errors: []
  } })
  const changes = route => route.fulfill({ json: { timezone, activity } })
  const preview = route => route.fulfill({ contentType: 'text/markdown', body: text })
  const routes = [
    ['**/api/assistant/workboard**', workboard],
    ['**/api/assistant/activity**', changes],
    ['**/api/workspace/file?**', preview]
  ]
  for (const [url, handle] of routes) await page.route(url, handle)
  try {
    await checkViews()
  } finally {
    for (const [url, handle] of routes) await page.unroute(url, handle)
  }

  async function checkViews() {
    const board = page.getByRole('region', { name: '事项看板', exact: true })
    const list = page.getByRole('region', { name: '事项列表', exact: true })
    const peek = page.getByRole('region', { name: '事项详情', exact: true })
    const search = page.getByRole('textbox', { name: '搜索事项', exact: true })
    const switchBoard = page.getByRole('button', { name: '看板', exact: true })
    const switchList = page.getByRole('button', { name: '列表', exact: true })
    const venue = page.locator('[data-record="venue"]:visible')
    const maximize = page.getByRole('button', { name: '最大化面板', exact: true })
    const restore = page.getByRole('button', { name: '还原面板', exact: true })

    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto(origin + '/assistant')
    await page.getByRole('button', { name: '助理选项', exact: true }).click()
    await page.getByRole('button', { name: '事项', exact: true }).click()
    await list.locator('[data-record="done"]').waitFor()
    if (await switchBoard.isVisible() || await switchList.isVisible()) throw new Error('窄栏不应提供视图切换')
    await maximize.click()
    await board.locator('[data-record="done"]').waitFor()
    await switchList.click()
    await list.locator('[data-record="venue"]').waitFor()
    if (await peek.isVisible()) throw new Error('列表自动打开了首条事项')

    await switchBoard.click()
    await page.getByRole('button', { name: /^需要我/ }).click()
    await search.fill('场地')
    await board.locator('[data-record="venue"]:visible').click()
    const venueDue = await venue.locator('time[aria-label]').getAttribute('datetime')
    if (!/^\d{4}-\d{2}-\d{2}$/.test(venueDue)) throw new Error('看板的事项缺少截止日期')
    await peek.getByRole('heading', { name: /选择分享会场地/ }).waitFor()
    const description = peek.getByText('先确认参会人数和场地预算。', { exact: true })
    const markdownHeading = peek.getByRole('heading', { name: '事项正文', exact: true })
    await description.waitFor()
    await markdownHeading.waitFor()
    const [descriptionBox, progressBox] = await Promise.all([
      description.boundingBox(),
      peek.getByRole('heading', { name: '进展', exact: true }).boundingBox()
    ])
    if (!descriptionBox || !progressBox || descriptionBox.y >= progressBox.y) throw new Error('事项描述应位于进展之前')
    await switchList.click()
    await list.locator('[data-record="venue"][aria-pressed="true"]:visible').waitFor()
    if (await venue.locator('time[aria-label]').getAttribute('datetime') !== venueDue) throw new Error('看板与列表的事项日期不一致')
    await peek.getByRole('heading', { name: /选择分享会场地/ }).waitFor()
    if (await search.inputValue() !== '场地') throw new Error('切换到列表清除了当前搜索')
    await peek.getByRole('button', { name: '关闭事项详情' }).press('Escape')
    await peek.waitFor({ state: 'hidden' })
    await page.waitForFunction(() => document.activeElement?.dataset.record === 'venue')

    await page.getByRole('button', { name: /^已结束/ }).click()
    await page.getByText('没有匹配的事项', { exact: true }).waitFor()
    if (await search.inputValue() !== '场地') throw new Error('切换筛选清除了搜索')
    await page.getByRole('button', { name: '清除搜索' }).click()
    await page.getByRole('button', { name: /^待处理/ }).click()
    await list.locator('[data-record="train"]:visible').click()
    await peek.locator('[data-resource="task:venue"]').first().click()
    await peek.getByRole('heading', { name: /选择分享会场地/ }).waitFor()
    await peek.getByRole('button', { name: '返回关联来源' }).click()
    await peek.getByRole('heading', { name: /确认出差车次/ }).waitFor()
    await peek.getByRole('button', { name: '关闭事项详情' }).click()
    await peek.waitFor({ state: 'hidden' })

    await restore.click()
    await list.locator('[data-record="train"]').waitFor()
    await switchBoard.waitFor({ state: 'hidden' })
    const divider = page.getByRole('separator', { name: '调整侧边栏宽度' })
    await divider.press('End')
    await switchBoard.click()
    await board.locator('[data-record="train"]').waitFor()
    await divider.press('Home')
    await list.locator('[data-record="train"]').waitFor()
    await switchBoard.waitFor({ state: 'hidden' })
    await maximize.click()
    await board.locator('[data-record="train"]').waitFor()
    if (await board.locator('[data-record="done"]').count()) throw new Error('还原再最大化丢失了待处理筛选')

    await page.goto(origin + '/assistant')
    await page.getByRole('button', { name: '打开侧边栏', exact: true }).click()
    await page.getByRole('button', { name: '动态', exact: true }).click()
    const feed = page.getByRole('region', { name: '工作动态' })
    await feed.getByRole('button', { name: '筛选' }).click()
    await page.getByRole('combobox', { name: '动态时间范围' }).selectOption('week')
    await feed.getByRole('button', { name: '筛选' }).click()
    const change = page.locator('[data-change^="task:train:"]').first()
    const summary = await change.getByText(text, { exact: true }).innerText()
    await change.click()
    const selected = peek.locator('.history-entry.is-target')
    if (await selected.locator('.history-content p').innerText() !== summary) throw new Error('未定位到同一条进展')
    const fileButton = peek.getByRole('button', { name: '查看源文件' })
    if (await fileButton.count() !== 1) throw new Error('详情应只有一个文件入口')
    await fileButton.click()
    const source = page.getByRole('region', { name: '源文件预览' })
    await source.locator('.yk-markdown-preview').getByText(summary, { exact: false }).first().waitFor()
    await page.keyboard.press('Escape')
    await source.waitFor({ state: 'hidden' })
    await peek.getByRole('button', { name: '返回动态' }).click()
    await peek.waitFor({ state: 'hidden' })
    await change.waitFor()
    await feed.getByRole('button', { name: '筛选' }).click()
    if (await page.getByRole('combobox', { name: '动态时间范围' }).inputValue() !== 'week') throw new Error('返回动态丢失时间筛选')
    await page.keyboard.press('Escape')

    await page.getByRole('button', { name: '隐藏侧边栏', exact: true }).click()
    await page.setViewportSize({ width: 1024, height: 900 })
    await page.getByRole('button', { name: '助理选项', exact: true }).click()
    await page.getByRole('button', { name: '事项', exact: true }).click()
    await venue.click()
    await peek.getByRole('heading', { name: /选择分享会场地/ }).waitFor()
    const detail = await peek.boundingBox()
    if (!detail || detail.x < 0 || detail.x + detail.width > 1025) {
      throw new Error('事项详情应保留在桌面侧边栏可视范围内')
    }
    const sourceButton = peek.getByRole('button', { name: '查看源文件', exact: true }).first()
    if (await sourceButton.evaluate(el => el.scrollWidth > el.clientWidth)) throw new Error('源文件文字超出按钮范围')
    await peek.getByRole('button', { name: '关闭事项详情' }).click()
    await peek.waitFor({ state: 'hidden' })
    if (await switchBoard.isVisible()) throw new Error('窄栏关闭详情后显示了看板入口')
    await maximize.click()
    await board.locator('[data-record="train"]').click()
    await peek.getByRole('heading', { name: /确认出差车次/ }).waitFor()
    await restore.click()
    await list.waitFor({ state: 'hidden' })
    await board.waitFor({ state: 'hidden' })
    await peek.getByRole('button', { name: '关闭事项详情' }).press('Escape')
    await peek.waitFor({ state: 'hidden' })
    await page.waitForFunction(() => document.activeElement?.dataset.record === 'train')
  }
}
