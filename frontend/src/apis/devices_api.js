import { apiGet, apiPost } from './base'
import { getApiToken } from './auth_context'

/** 校验观看租约的协议响应，未知模式不能变成可输入状态。 */
function browserLease(data) {
  if (
    typeof data?.instance_id !== 'string' || !data.instance_id ||
    typeof data?.connection_id !== 'string' || !data.connection_id ||
    !['agent', 'human'].includes(data.mode)
  ) throw new Error('浏览器状态响应无效，请重新连接')
  return { instance_id: data.instance_id, connection_id: data.connection_id, inputEnabled: data.mode === 'human' }
}

/** 首帧认证完成后同步交接已打开的连接，后续二进制帧只交给 noVNC。 */
function openViewer(
  { onReady, onError, onClose },
  path = '/api/devices/cube-browser/view',
  getToken = getApiToken
) {
  if (typeof WebSocket === 'undefined') throw new Error('当前浏览器不支持 WebSocket，请更换浏览器')
  const token = getToken()
  if (!token) throw new Error('请先登录后连接浏览器')
  const url = new URL(path, window.location.origin)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  const socket = new WebSocket(url.href)
  socket.binaryType = 'arraybuffer'
  let closed = false
  const timeout = setTimeout(() => fail('浏览器连接超时，请重新连接'), 15000)

  /** 断开仅结束观看，不改变服务端持久接管模式。 */
  function disconnect() {
    if (closed) return
    closed = true
    clearTimeout(timeout)
    socket.onopen = null
    socket.onmessage = null
    socket.removeEventListener('error', handleError)
    socket.removeEventListener('close', handleClose)
    if (socket.readyState < 2) socket.close()
  }
  /** 失败先回收连接，再通知界面显示恢复入口。 */
  function fail(message, code) {
    if (closed) return
    disconnect()
    onError(Object.assign(new Error(message), { code }))
  }
  /** WebSocket 不提供 HTTP 错误正文，给出显式重连路径。 */
  function handleError() {
    fail('浏览器观看连接失败，请重新连接')
  }
  /** 只通知服务端主动关闭，主动清理不产生额外错误。 */
  function handleClose() {
    if (closed) return
    disconnect()
    onClose()
  }
  socket.onopen = () => {
    if (closed) return
    if (getToken() !== token) {
      fail('登录身份已变化，请重新连接')
      return
    }
    socket.send(JSON.stringify({ token }))
  }
  socket.onmessage = (event) => {
    if (closed) return
    try {
      const data = JSON.parse(event.data)
      if (data?.error) {
        const { error } = data
        fail(
          typeof error === 'string' ? error : error.message || '浏览器观看连接失败',
          typeof error.code === 'string' ? error.code : undefined
        )
        return
      }
      const lease = browserLease(data)
      clearTimeout(timeout)
      socket.onmessage = null
      onReady(socket, lease)
    } catch (error) {
      fail(error instanceof SyntaxError ? '浏览器握手响应无效，请重新连接' : error.message)
    }
  }
  socket.addEventListener('error', handleError)
  socket.addEventListener('close', handleClose)
  return { disconnect }
}

/** 将控制响应限定为调用时的观看连接。 */
async function controlViewer(path, { instance_id, connection_id, action }, options, requiresAuth = true) {
  const lease = browserLease(await apiPost(path, { instance_id, connection_id, action }, options, requiresAuth))
  if (lease.instance_id !== instance_id || lease.connection_id !== connection_id) {
    throw new Error('浏览器观看连接已失效，请重新连接')
  }
  return lease
}

export const devicesApi = {
  list: (options) => apiGet('/api/devices', options),
  getBrowserEnrollment: (options) => apiGet('/api/devices/sandbox-browser', options),
  enrollBrowser: (options) => apiPost('/api/devices/sandbox-browser', {}, options)
}

/** @typedef {{ instance_id: string, connection_id: string, inputEnabled: boolean }} BrowserLease */
/** @typedef {{ onReady: (socket: WebSocket, lease: BrowserLease) => void, onError: (error: Error) => void, onClose: () => void }} ViewerHandlers */
/** @typedef {{ instance_id: string, connection_id: string, action: 'status' | 'takeover' | 'release' }} ViewerControl */
/** @typedef {{ openViewer: (handlers: ViewerHandlers) => { disconnect: () => void }, controlViewer: (body: ViewerControl, options?: object) => Promise<BrowserLease>, identityKey: () => string }} BrowserViewerApi */
/** @type {BrowserViewerApi & { startCubeBrowser: (options?: object) => Promise<object> }} */
export const personalBrowserApi = {
  startCubeBrowser: (options) => apiPost('/api/devices/cube-browser', {}, options),
  openViewer,
  controlViewer: (body, options) => controlViewer('/api/devices/cube-browser/control', body, options),
  identityKey: () => getApiToken()
}

/** 仅传输接管凭据，不访问产品 JWT，也不拥有交还或恢复状态。 */
export function createBrowserTakeoverApi(turnId, waitpointId, getToken) {
  const path = `/api/devices/browser-takeover/${encodeURIComponent(turnId)}/${encodeURIComponent(waitpointId)}`
  const credentials = () => ({ Authorization: `Bearer ${getToken()}` })
  return {
    complete: (options) => apiPost(`${path}/complete`, {}, { ...options, headers: credentials() }, false),
    redeem: (ticket, options) => apiPost(`${path}/redeem`, { ticket, viewer_token: getToken() }, options, false),
    openViewer: (handlers) => openViewer(handlers, `${path}/view`, getToken),
    controlViewer: (body, options) => controlViewer(`${path}/control`, body, {
      ...options, headers: credentials()
    }, false),
    identityKey: () => getToken()
  }
}
