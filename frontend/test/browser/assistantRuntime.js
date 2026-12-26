// 独立环境、真实 API/worker/数据库，不拦截请求；使用 assistant_replay_server。
// 登录测试账号后运行：playwright-cli -s=<session> run-code --filename=frontend/test/browser/assistantRuntime.js
async page => {
  const check = (condition, message) => { if (!condition) throw new Error(message) }
  const poll = async (read, done, label) => {
    const deadline = Date.now() + 40000
    while (Date.now() < deadline) {
      const value = await read()
      if (done(value)) return value
      await page.waitForTimeout(200)
    }
    throw new Error('超时：' + label)
  }
  const token = await page.evaluate(() => localStorage.getItem('user_token'))
  check(token, '请先用真实测试账号登录')
  const headers = { Authorization: 'Bearer ' + token }
  const origin = page.url().split('/').slice(0, 3).join('/')
  const api = async path => {
    const response = await page.request.get(origin + '/api/' + path, { headers })
    check(response.ok(), path + ' 返回 ' + response.status())
    return response.json()
  }
  await page.goto(origin + '/agent-manage')
  const { assistant } = await api('assistant')
  check(assistant, '隔离账号须已登记助理')
  const id = assistant.thread_id
  const assistantSessionPath = `v1/agents/me/assistant/sessions/${id}`
  const main = page.locator('.assistant-workspace > .chat > .chat-content-container > .chat-main')
  const input = page.getByRole('textbox', { name: '向助理发送消息，@ 引用资源', exact: true })
  await input.waitFor()
  const assistantTab = page.getByRole('navigation', { name: '智能体管理视图切换' }).getByRole('button', { name: /^助理/ })
  check(await assistantTab.getAttribute('aria-pressed') === 'true', '智能体管理默认打开助理')
  const send = async text => {
    await poll(() => input.getAttribute('contenteditable'), value => value === 'true', '输入恢复可编辑')
    await input.fill(text)
    const accepted = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/events'))
    await page.getByRole('button', { name: '发送消息', exact: true }).click()
    const response = await accepted
    check(response.url() === `${origin}/api/${assistantSessionPath}/events`, '主对话发送未使用助理专用接口')
    check(response.status() === 202, '消息提交未接受')
    const receipt = await response.json()
    check(response.request().postDataJSON().events[0].yuxi.mode === 'steer', '发送没有使用 steer')
    return receipt
  }
  const terminal = async receipt => {
    const consumed = await poll(() => api(`${assistantSessionPath}/inputs/${receipt.input_id}`), value => value.status === 'consumed', 'Input 消费')
    return poll(() => api(`${assistantSessionPath}/turns/${consumed.turn_id}`), value => ['completed', 'failed', 'cancelled'].includes(value.status), '真实 Turn 终态')
  }
  const delivery = main.getByText('这是通过 send 发出的消息。', { exact: true })
  const previous = await delivery.count()
  const turn = await terminal(await send('ASSISTANT_SEND 浏览器显式沟通验收'))
  check(turn.status === 'completed', '助理未完成聊天交付')
  await delivery.nth(previous).waitFor()
  await page.reload()
  await delivery.nth(previous).waitFor()
}
