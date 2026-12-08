const DRAIN_TIMEOUT_MS = 30000

export function installBrowserHandoff(Client, Bridge, Tabs, chrome, options = {}) {
  const drainTimeoutMs = options.drainTimeoutMs ?? DRAIN_TIMEOUT_MS
  const storageKey = 'yuxi_browser_handoff_v1'
  let mode = 'requesting'
  let epoch = 0
  let handedBack = false
  let transfer = null
  let transferFailed = false
  const admitted = new Map()
  const running = new Set()
  const observed = new Map()
  const unavailable = new Map()
  const ready = chrome.storage.local.get(storageKey).then((value) => {
    const saved = value[storageKey]
    // 排空中断后重启只能停在请求中：既不让 Agent 继续，也不开放人工输入。
    mode = saved?.mode === 'human' || saved?.mode === 'requesting' ? saved.mode : 'agent'
    handedBack = saved?.handedBack === true
  })
  const persist = () => chrome.storage.local.set({ [storageKey]: { mode, handedBack } })
  const refused = (id, code = 'browser_human_control') => ({
    id, status: 'refused',
    error: {
      code,
      message: code === 'browser_observation_required'
        ? '用户已交还浏览器。先调用 browser_observe 重新观察当前活动标签，再决定下一步；不要重放交接前的操作。'
        : '用户正在接管浏览器，操作未执行。等待用户明确结束接管后重新观察；不要重试点击、输入或导航。'
    }
  })

  const originalDispatch = Client.prototype.dispatch
  Client.prototype.dispatch = async function (connection, message) {
    const receivedEpoch = epoch
    const receivedMode = mode
    await ready
    if (receivedMode !== 'agent' || mode !== 'agent' || receivedEpoch !== epoch) {
      const response = refused(message.operation_id)
      this.result(connection, message.operation_id, response.status, {}, response.error)
      return
    }
    admitted.set(message.operation_id, epoch)
    try {
      return await originalDispatch.call(this, connection, message)
    } finally {
      admitted.delete(message.operation_id)
    }
  }

  const originalBridgeDispatch = Bridge.prototype.dispatch
  Bridge.prototype.dispatch = async function (request) {
    if (mode !== 'agent' || admitted.get(request.id) !== epoch) return refused(request.id)
    const needsObservation = handedBack && observed.get(request.session_id) !== epoch
    // 只有当前选中标签无法观察时才允许 open，避免交还后未经观察就抢走用户标签。
    if (needsObservation && request.method !== 'observe'
      && !(request.method === 'open' && unavailable.get(request.session_id) === epoch)) {
      return refused(request.id, 'browser_observation_required')
    }
    let finish
    const active = new Promise((resolve) => { finish = resolve })
    running.add(active)
    try {
      if (handedBack && request.method === 'observe') {
        const session = this.tabs.tasks.get(request.session_id)
        const tab = session && session.tabId !== null
          ? await chrome.tabs.get(session.tabId).catch(() => null)
          : (await chrome.tabs.query({ active: true, lastFocusedWindow: true }))[0]
        if (!tab || tab.id === undefined || !/^https?:\/\//i.test(tab.url ?? '')) {
          unavailable.set(request.session_id, epoch)
          return { id: request.id, status: 'refused', error: {
            code: 'browser_active_tab_unavailable', message: '当前选中的标签不是网页，无法重新观察；请先 browser_open 打开网页，再 browser_observe。'
          } }
        }
        if (!session) {
          this.tabs.tasks.set(request.session_id, {
            id: request.session_id, tabId: tab.id, observation: null,
            attached: false, revision: 0, busy: false
          })
        }
      }
      const result = await originalBridgeDispatch.call(this, request)
      if (request.method === 'observe' && result.status === 'executed' && result.result?.observation_id) {
        observed.set(request.session_id, epoch)
      }
      return result
    } finally {
      running.delete(active)
      finish()
    }
  }

  // 人工控制期间不关闭任何标签：aBridge 的撤销、租约过期和连接恢复仍可退休任务。
  const originalRemove = Tabs.prototype.removeOwned
  Tabs.prototype.removeOwned = async function (tabId) {
    await ready
    if (mode !== 'agent') {
      this.ownedTabs.delete(tabId)
      await this.persistOwnership()
      return
    }
    // 连接恢复与任务过期也会触发关闭。接管必须等待已经发出的关闭完成。
    const removing = originalRemove.call(this, tabId)
    running.add(removing)
    try {
      return await removing
    } finally {
      running.delete(removing)
    }
  }

  return async function control(client, command) {
    await ready
    if (transferFailed) throw new Error('Browser handoff failed; reconnect the browser before continuing')
    if (command?.action === 'status') return { mode }
    if (command?.action === 'takeover') {
      if (transfer || mode === 'human') return { mode }
      mode = 'requesting'
      epoch++
      transfer = (async () => {
        // 在等待排空前先持久化禁入；重启只能停在请求中，不能自行交还或开放输入。
        await persist()
        let timer
        const drained = await Promise.race([
          Promise.allSettled([...running]).then(() => true),
          new Promise((resolve) => { timer = setTimeout(() => resolve(false), drainTimeoutMs) })
        ])
        clearTimeout(timer)
        // 排空超时不能开放输入，否则在途动作会与人工输入交错；回到 Agent 态由用户重新接管。
        if (!drained || mode !== 'requesting') {
          if (mode === 'requesting') {
            mode = 'agent'
            await persist()
          }
          return { mode }
        }
        mode = 'human'
        await persist()
        return { mode }
      })().catch(() => { transferFailed = true }).finally(() => { transfer = null })
      // 控制请求不占住 launcher 的同步 IPC；status 与心跳必须能在慢动作排空期间继续。
      return { mode }
    }
    if (command?.action !== 'release' || mode !== 'human' || transfer) {
      throw new Error('Browser control state changed; reconnect before continuing')
    }
    const tabs = client.bridge.tabs
    for (const session of tabs.tasks.values()) {
      if (session.attached && session.tabId !== null) {
        await chrome.debugger.detach({ tabId: session.tabId }).catch(() => {})
      }
    }
    // 保留人工期间使用过的标签，退休旧任务引用与清理权限。第一次观察重新绑定当前标签。
    tabs.ownedTabs.clear()
    await tabs.persistOwnership()
    tabs.tasks.clear()
    observed.clear()
    unavailable.clear()
    epoch++
    handedBack = true
    // 发布成功前仍保持禁入，存储失败不能让 Agent 与人工同时获得输入。
    await chrome.storage.local.set({ [storageKey]: { mode: 'agent', handedBack } })
    mode = 'agent'
    return { mode }
  }
}
