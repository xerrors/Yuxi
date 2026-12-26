// 将短视频 proof.mp4 放在 /tmp/yuxi-public-media-assets，使用独立浏览器会话。
// playwright-cli -s=<session> run-code --filename=frontend/test/browser/assistantRemoteMedia.js
async page => {
  const check = (condition, label) => { if (!condition) throw new Error(label) }
  const poll = async (read, label) => {
    const end = Date.now() + 15000
    while (Date.now() < end) {
      if (await read()) return
      await page.waitForTimeout(50)
    }
    throw new Error('超时：' + label)
  }
  const origin = page.url().split('/').slice(0, 3).join('/')
  const agent = { agent_id: 'remote-media-agent', name: '媒体验证', can_run: true, is_default: true,
    is_assistant: true, config_json: { context: {} }, configurable_items: {}, metadata: {} }
  const assistant = { id: 'remote-media-assistant', agent_id: agent.agent_id, thread_id: 'remote-media-thread',
    name: '小析', icon: '/icons/assistant/orbit.svg', system_prompt: '' }
  const videoUrl = 'https://media.example.com/watch'
  const parts = [
    { type: 'video', url: videoUrl, name: 'watch' },
    { type: 'audio', path: '/home/user/sound.wav', name: 'sound.wav', mime_type: 'audio/wav', size: 88278 }
  ]
  const run = { id: 'remote-run', turn_id: 'remote-turn', status: 'completed', artifacts: [] }

  await page.route('https://api.github.com/**', route => route.fulfill({ json: {} }))
  const videoAuthorization = []
  await page.route(videoUrl, async route => {
    videoAuthorization.push(await route.request().headerValue('authorization'))
    await route.fulfill({ path: '/tmp/yuxi-public-media-assets/proof.mp4', contentType: 'video/mp4' })
  })
  await page.route('**/api/**', async route => {
    const path = route.request().url().split('?')[0].replace(origin, '')
    let json = { data: [], files: [], attachments: [], skills: [], projects: [], entries: [], config: {} }
    if (path.endsWith('/system/info')) json = { success: true, data: { branding: { name: '语析', logo: '/favicon.svg' } } }
    if (path.endsWith('/discovery')) json = { capabilities: { features: { assistant: true } } }
    if (path.endsWith('/auth/me')) json = { id: 'remote-user', uid: 'remote-user', username: '媒体验证', role: 'superadmin' }
    if (path.endsWith('/check-first-run')) json = { first_run: false }
    if (path === '/api/user/config') json = { enable_memory: true }
    if (path === '/api/agent') json = { agents: [agent] }
    if (path === '/api/agent/' + agent.agent_id) json = agent
    if (path === '/api/projects') json = []
    if (path === '/api/assistant') json = { assistant, model_available: true, model_error: '' }
    if (path === '/api/assistant/sessions') json = { sessions: [] }
    if (path === '/api/v1/agents/sessions') json = { data: [], has_more: false }
    if (path.endsWith('/remote-media-thread') || path.endsWith('/viewed')) json = {
      id: assistant.thread_id, object: 'agent.session', status: 'completed', agent: { id: agent.agent_id },
      metadata: {}, yuxi: { title: '公网媒体验证', context: {}, config: {}, current_turn: null }
    }
    if (path === '/api/assistant/conversation/remote-media-thread') json = { object: 'list', has_more: false, first_id: '2', last_id: '2', yuxi: { runs: [run] },
      data: parts.map((part, index) => ({ id: `2:send:remote-send:part:${index}`, type: 'message', role: 'assistant',
        cursor: 'message:2', source_message_id: 2, source_index: index, turn_id: run.turn_id, run_id: run.id, created_at: '2026-11-06T00:00:00Z',
        content: [], parts: [part] })) }
    if (path.endsWith('/state')) json = { agent_state: {}, interrupt: null }
    if (path.endsWith('/queue')) json = { inputs: [], status: 'ready', queue_paused: false }
    if (path.endsWith('/cooperation')) json = { sessions: [], members: [], edges: [] }
    if (path.endsWith('/feedback')) json = { items: [] }
    return route.fulfill({ json })
  })
  await page.addInitScript(() => {
    if (!['http:', 'https:'].includes(location.protocol)) return
    localStorage.setItem('user_token', 'remote-media-fixture')
  })
  const main = page.locator('.assistant-workspace > .chat > .chat-content-container > .chat-main')
  const options = page.getByRole('button', { name: '助理选项', exact: true })

  let release
  const held = new Promise(resolve => { release = resolve })
  await page.route('**/artifacts/**sound.wav?download=true', async route => {
    await held
    await route.abort()
  })
  const isAudioDownload = request => request.url().includes('/artifacts/') && request.url().includes('sound.wav')
  try {
    await page.goto(origin + '/assistant')
    const player = main.locator('video')
    await player.waitFor()
    const playing = await player.elementHandle()
    await playing.evaluate(async node => {
      node.muted = true
      node.loop = true
      await node.play()
    })
    await poll(() => playing.evaluate(node => node.currentTime > 0 && !node.paused), '公网视频播放')

    const requested = page.waitForRequest(isAudioDownload)
    await main.getByRole('button', { name: '播放音频 sound.wav', exact: true }).click()
    await requested
    await options.click()
    await page.getByRole('button', { name: '计划任务', exact: true }).click()
    await page.getByRole('region', { name: '助理计划任务', exact: true }).waitFor()
    check(await playing.evaluate(node => !node.paused), '打开助理计划任务不应中断当前对话媒体')
    check(videoAuthorization.length > 0 && videoAuthorization.every(value => value === null), '公网媒体请求携带了平台凭据')
  } finally {
    release()
    await page.goto('about:blank')
    await page.unrouteAll({ behavior: 'ignoreErrors' })
  }
}
