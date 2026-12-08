// 在已登录、已打开会话且后端 viewer 可用的页面执行；不会自动创建浏览器或向远端页面输入。
// 首次环境需用户先点“连接浏览器”。场景结束时显式交还 Agent，保留远端页面。
// prettier-ignore
async (page) => {
  const check = (value, message) => { if (!value) throw new Error(message) }
  const actions = []
  const connections = []
  const onSocket = socket => {
    if (!socket.url().includes('/api/devices/sandbox-browser/view')) return
    check(new URL(socket.url()).search === '', '观看 URL 不得携带 token')
    const connection = { authenticated: false, binary: false }
    connections.push(connection)
    socket.on('framesent', ({ payload }) => {
      if (typeof payload !== 'string') return
      const frame = JSON.parse(payload)
      check(Object.keys(frame).join(',') === 'token' && Boolean(frame.token), '首帧认证协议错误')
      connection.authenticated = true
    })
    socket.on('framereceived', ({ payload }) => { if (typeof payload !== 'string') connection.binary = true })
  }
  const onRequest = request => {
    if (request.url().endsWith('/api/devices/sandbox-browser/control')) actions.push(request.postDataJSON().action)
  }
  page.on('websocket', onSocket)
  page.on('request', onRequest)
  try {
    const open = page.getByRole('button', { name: '打开侧边栏', exact: true })
    if (await open.isVisible()) await open.click()
    const browserTab = page.getByRole('tab', { name: '浏览器', exact: true })
    if (await browserTab.count()) await browserTab.click()
    else {
      const start = page.getByRole('button', { name: '新建开始页', exact: true })
      if (await start.isVisible()) await start.click()
      await page.getByRole('button', { name: '浏览器', exact: true }).click()
    }
    const panel = page.getByRole('region', { name: '沙盒浏览器', exact: true })
    await panel.waitFor({ state: 'visible' })
    if (await panel.getByRole('button', { name: '重新连接', exact: true }).isVisible()) {
      await panel.getByRole('button', { name: '重新连接', exact: true }).click()
    }
    await panel.getByText(/^(仅观看|已保留控制权，当前只读)$/).waitFor()
    await panel.locator('canvas').waitFor({ state: 'visible' })
    await panel.getByRole('button', { name: /^(取得控制权|恢复控制)$/ }).click()
    await panel.getByText('你正在控制', { exact: true }).waitFor({ timeout: 60000 })
    await page.screenshot({ path: '/tmp/yuxi-browser-human.png', animations: 'disabled' })
    const releases = actions.filter(action => action === 'release').length
    await page.getByRole('button', { name: '隐藏侧边栏', exact: true }).click()
    await page.getByRole('button', { name: '打开侧边栏', exact: true }).click()
    await panel.getByRole('button', { name: '重新连接', exact: true }).click()
    await panel.getByText('已保留控制权，当前只读', { exact: true }).waitFor()
    check(actions.filter(action => action === 'release').length === releases, '隐藏或重连偷偷交还控制权')
    await panel.getByRole('button', { name: '恢复控制', exact: true }).click()
    await panel.getByText('你正在控制', { exact: true }).waitFor({ timeout: 60000 })
    await panel.getByRole('button', { name: '停止控制', exact: true }).click()
    await panel.getByText('仅观看', { exact: true }).waitFor()
    check(await panel.locator('canvas').isVisible(), '交还后远端画面消失')
    check(connections.length >= 1 && connections.every(connection => connection.authenticated && connection.binary), '观看未完成认证和二进制画面交付')
    await page.screenshot({ path: '/tmp/yuxi-browser-released.png', animations: 'disabled' })
    return { state: 'confirmed takeover, hide/reconnect read-only, explicit release', connections: connections.length }
  } finally {
    page.off('websocket', onSocket)
    page.off('request', onRequest)
  }
}
