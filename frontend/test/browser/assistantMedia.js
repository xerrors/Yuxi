// 登录隔离测试账号，准备 proof.png/proof.txt/proof.wav/proof.mp4，并启用 assistant_replay_server。
// playwright-cli -s=<session> run-code --filename=frontend/test/browser/assistantMedia.js
async page => {
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const poll = async (read, done, label) => {
    const deadline = Date.now() + 60000
    while (Date.now() < deadline) {
      const value = await read()
      if (done(value)) return value
      await page.waitForTimeout(200)
    }
    throw new Error('超时：' + label)
  }
  const origin = page.url().split('/').slice(0, 3).join('/')
  const token = await page.evaluate(() => localStorage.getItem('user_token'))
  check(token, '需要已登录的隔离测试账号')
  const headers = { Authorization: 'Bearer ' + token }
  const api = async path => {
    const response = await page.request.get(origin + '/api/' + path, { headers })
    check(response.ok(), '读取失败：' + path)
    return response.json()
  }
  await page.setViewportSize({ width: 1440, height: 1100 })
  await page.goto(origin + '/assistant')
  const current = await api('assistant')
  const id = current.assistant.thread_id
  const main = page.locator('.assistant-workspace > .chat > .chat-content-container > .chat-main')
  const input = page.getByRole('textbox', { name: '向助理发送消息，@ 引用资源', exact: true })
  await input.waitFor()
  const send = async text => {
    await poll(() => input.getAttribute('contenteditable'), value => value === 'true', '输入恢复')
    await input.fill(text)
    const accepted = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/events'))
    await page.getByRole('button', { name: '发送消息', exact: true }).click()
    const response = await accepted
    check(response.status() === 202, '输入未接受')
    const receipt = await response.json()
    const consumed = await poll(() => api(`v1/agents/sessions/${id}/inputs/${receipt.input_id}`), value => value.status === 'consumed', 'Input 消费')
    const turn = await poll(() => api(`v1/agents/sessions/${id}/turns/${consumed.turn_id}`), value => ['completed', 'failed', 'cancelled'].includes(value.status), 'Turn 终态')
    check(turn.status === 'completed', '运行失败')
  }
  await send('ASSISTANT_MEDIA AUDIO_VIDEO 展示文件成果')
  await main.locator('.assistant-message-media[data-media-type="video"]').last().waitFor()
  const message = main.locator('.group-box').filter({ has: page.locator('[data-media-type="video"]') }).last()
  const image = message.locator('img[alt="proof.png"]')
  await poll(() => image.evaluate(node => node.complete && node.naturalWidth), Boolean, '实际图片解码')
  for (const kind of ['audio', 'video']) {
    const play = message.getByRole('button', { name: kind === 'audio' ? /^播放音频/ : /^播放视频/ })
    await play.focus()
    await page.keyboard.press('Enter')
    const media = message.locator(kind)
    await media.waitFor()
    check(await media.evaluate(node => node.controls && !node.autoplay), '原生播放控件缺失')
    await poll(() => media.evaluate(node => node.currentTime > 0 && !node.error), Boolean, '实际媒体播放')
    await media.evaluate(node => node.pause())
  }
  const fileCard = message.locator('[data-media-type="file"]')
  await fileCard.hover()
  const actions = fileCard.getByRole('button', { name: /^更多操作 / })
  const downloadItem = page.getByRole('menuitem', { name: '下载', exact: true })
  await actions.click()
  await downloadItem.waitFor()
  await page.keyboard.press('Escape')
  await downloadItem.waitFor({ state: 'hidden' })
  check(await actions.evaluate(node => node === document.activeElement), 'Escape 后焦点未返回附件按钮')
  const download = page.waitForEvent('download')
  await actions.click()
  await downloadItem.click()
  const downloaded = await download
  check(downloaded.suggestedFilename() === 'proof.txt', '下载文件名错误')
}
