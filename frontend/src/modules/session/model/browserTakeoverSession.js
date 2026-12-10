import { shallowReactive, shallowReadonly } from 'vue'
import { createBrowserTakeoverApi } from '@/apis/devices_api'

/** 生成本次观看的证明；兑换重试始终复用持久化的原值。 */
function createViewerToken() {
  return Array.from(crypto.getRandomValues(new Uint8Array(32)), byte => byte.toString(16).padStart(2, '0')).join('')
}

/** 拥有接管页的持久意图与恢复流程；服务端确认前不发布 finished。 */
export function createBrowserTakeoverSession({ storage = sessionStorage } = {}) {
  const state = shallowReactive({ key: '', phase: 'idle', viewer: null, busy: false, error: '' })
  let target = null
  let redemption = null

  /** 失效旧页面的发布权限，不取消已经发出的交还请求。 */
  function dispose() {
    target = null
    redemption?.abort()
    redemption = null
  }

  /** 只有当前目标的响应可以发布状态或清理其持久凭据。 */
  function finish(current) {
    if (target !== current) return
    storage.removeItem(current.key)
    state.phase = 'finished'
    state.viewer = null
    state.error = ''
  }

  /** 确认交还结果；观看失效后也用它收口，尚未交还时保留当前观看。 */
  async function recover() {
    const current = target
    if (!current || state.busy) return false
    state.busy = true
    state.error = ''
    try {
      await current.api.complete()
      finish(current)
      return true
    } catch (cause) {
      if (target !== current) return false
      if (cause.response?.data?.detail?.code === 'browser_takeover_not_returned') {
        state.viewer = current.viewer
      } else {
        state.error = cause.message
      }
      return false
    } finally {
      if (target === current) state.busy = false
    }
  }

  /** 包装观看接口，交还意图先落盘，再执行不会被卸载取消的 HTTP。 */
  function createViewer(current) {
    return {
      openViewer: (handlers) => current.api.openViewer(handlers),
      identityKey: () => current.api.identityKey(),
      async controlViewer(body, options) {
        if (target !== current) throw new Error('接管目标已变化，请重新连接')
        if (body.action === 'takeover' && state.phase === 'returning') {
          throw new Error('正在交还浏览器，请重试交还')
        }
        if (body.action === 'release') {
          storage.setItem(current.key, `returning:${current.token}`)
          state.phase = 'returning'
        }
        let lease
        try {
          lease = await current.api.controlViewer(body, {
            ...options,
            ...(body.action === 'release' ? { signal: undefined } : {})
          })
        } catch (cause) {
          if (body.action === 'release' && target === current) {
            await recover()
            if (target === current && state.phase === 'finished') {
              return { instance_id: body.instance_id, connection_id: body.connection_id, inputEnabled: false }
            }
          }
          throw cause
        }
        if (target !== current) return lease
        if (!lease.inputEnabled && body.action === 'release') finish(current)
        if (!lease.inputEnabled && body.action === 'status' && state.phase === 'returning') {
          await recover()
        }
        return lease
      }
    }
  }

  /** 切换目标即撤销旧响应的发布权限；凭据仅保存在当前标签页。 */
  function select({ turnId, waitpointId }) {
    dispose()
    const key = `browser-takeover:${turnId}:${waitpointId}`
    const stored = /^(pending|ready|returning):([a-f0-9]{64})$/.exec(storage.getItem(key) ?? '')
    const current = { key, token: stored?.[2] ?? createViewerToken() }
    current.api = createBrowserTakeoverApi(turnId, waitpointId, () => current.token)
    current.viewer = createViewer(current)
    target = current
    Object.assign(state, { key, phase: stored?.[1] ?? 'idle', viewer: null, busy: false, error: '' })
    if (state.phase === 'ready') state.viewer = current.viewer
    if (state.phase === 'returning') return recover()
  }

  /** 显式兑换；pending 跨重载复用证明，旧目标成功也不得消耗新目标的 ticket。 */
  async function redeem(ticket) {
    const current = target
    if (!current || state.busy || !ticket || !['idle', 'pending'].includes(state.phase)) return false
    const request = new AbortController()
    redemption = request
    state.busy = true
    state.error = ''
    try {
      storage.setItem(current.key, `pending:${current.token}`)
      state.phase = 'pending'
      await current.api.redeem(ticket, { signal: request.signal })
      if (target !== current) return false
      storage.setItem(current.key, `ready:${current.token}`)
      state.phase = 'ready'
      state.viewer = current.viewer
      return true
    } catch (cause) {
      if (target === current) {
        state.error = cause.response?.data?.detail?.code === 'browser_takeover_expired'
          ? '接管链接已过期，请返回发起任务的应用。'
          : cause.message
      }
      return false
    } finally {
      if (target === current) {
        redemption = null
        state.busy = false
      }
    }
  }

  return { state: shallowReadonly(state), select, redeem, recover, dispose }
}
