// 在前端开发服务器上运行 playwright-cli run-code --filename=frontend/test/browser/knowledgeFileReading.js
// 回放同一条会话记录。切换部门应关闭旧正文，再次打开时按新权限重新请求。
// prettier-ignore
async page => {
  const origin = new URL(page.url()).origin
  const file = { kb_id: 'shared', file_id: 'manual', filename: 'manual.md' }
  const call = {
    call_id: 'lookup', status: 'completed', turn_id: 'turn',
    yuxi: { run_id: 'run', message_id: 'message', created_at: '2026-01-01T00:00:01Z' }
  }
  const items = [
    { ...call, id: 'call', type: 'function_call', name: 'search_file', arguments: '{"query":"manual"}' },
    { ...call, id: 'result', type: 'function_call_output', output: [{ type: 'input_text', text: JSON.stringify({ files: [file] }) }] }
  ]
  const reads = []
  const managementRequests = []
  let revoked = false
  const replay = route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 1, department_id: 2, role: 'user' } })
    if (path.endsWith('/sessions/a')) return route.fulfill({ json: { id: 'a', status: 'completed', agent: { id: 'reader' }, yuxi: {} } })
    if (path.endsWith('/items')) return route.fulfill({ json: {
      data: items, has_more: false, yuxi: { runs: [{ id: 'run', turn_id: 'turn', status: 'completed', artifacts: [] }] }
    } })
    if (path.endsWith('/queue')) return route.fulfill({ json: { inputs: [], status: 'completed' } })
    if (path === '/api/v1/knowledge/tools/open_kb_document') {
      reads.push(route.request().postDataJSON())
      if (revoked) return route.fulfill({ status: 404, json: { detail: '文档不可用' } })
      return route.fulfill({ json: { ...file, start_line: 1, end_line: 1, total_lines: 1, content: '1\t仅共享用户可见' } })
    }
    if (path.endsWith('/basic') || path.endsWith('/content')) {
      managementRequests.push(path)
      return route.fulfill({ status: 403, json: {} })
    }
    return route.fulfill({ json: { data: [], files: [] } })
  }
  const api = origin + '/api/**'
  await page.route(api, replay)
  try {
    await page.goto(origin + '/test/browser/fixtures/threadSession.html')
    await page.waitForFunction(() => window.readingFixture)
    await page.evaluate(() => {
      const { views, user } = window.readingFixture
      views.pop()
      // 搜索结果不含文档能力。即使目录尚未加载，也应允许打开只读原文。
      user.applySession({ role: 'user', access_token: 'reading-fixture', user_id: 1, department_id: 1 })
    })
    await page.getByRole('button', { name: /manual/ }).click()
    const hit = page.getByRole('button', { name: file.filename, exact: true })
    const reader = page.getByRole('region', { name: '知识文档正文' })
    const content = reader.getByText('仅共享用户可见', { exact: true })
    await hit.click()
    await content.waitFor()
    revoked = true
    await page.evaluate(() => window.readingFixture.user.getCurrentUser())
    await reader.waitFor({ state: 'detached' })
    await hit.press('Enter')
    await reader.getByRole('alert').waitFor()
    if (await content.count()) throw new Error('撤权后仍显示旧正文')
    if (managementRequests.length) throw new Error('普通用户不能请求管理接口')
    if (reads.length !== 2 || reads.some(r => r.kb_id !== file.kb_id || r.file_id !== file.file_id)) {
      throw new Error('每次打开都应读取命中的原文')
    }
    await reader.getByRole('button', { name: '关闭文档' }).click()
    await reader.waitFor({ state: 'detached' })
    return { opened: true, revoked: true }
  } finally {
    await page.unroute(api, replay)
  }
}
