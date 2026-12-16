import { apiPost } from './base'
import { getApiToken } from './auth_context'

const root = '/api/user/sandbox/browser'

/** 首帧认证后立即交给 noVNC，避免在异步回调期间遗漏第一个 RFB 帧。 */
function openViewer({ onReady, onError }) {
  const token = getApiToken()
  if (!token) throw new Error('请先登录后连接浏览器')
  const url = new URL(`${root}/view`, window.location.origin)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  const socket = new WebSocket(url.href)
  socket.binaryType = 'arraybuffer'
  let closed = false
  const timeout = setTimeout(() => fail('浏览器连接超时，请重新连接'), 35000)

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
  function fail(message, code) {
    if (closed) return
    disconnect()
    onError(Object.assign(new Error(message), { code }))
  }
  function handleError() {
    fail('浏览器观看连接失败，请重新连接')
  }
  function handleClose() {
    fail('浏览器观看已断开，请重新连接')
  }

  socket.onopen = () => {
    if (getApiToken() !== token) {
      fail('登录身份已变化，请重新连接')
      return
    }
    socket.send(JSON.stringify({ token }))
  }
  socket.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data)
      if (data?.error) {
        fail(data.error.message || '浏览器观看连接失败', data.error.code)
        return
      }
      if (
        typeof data?.connection_id !== 'string' ||
        !data.connection_id ||
        data.input_enabled !== false
      ) {
        fail('浏览器状态响应无效，请重新连接')
        return
      }
      clearTimeout(timeout)
      socket.onmessage = null
      onReady(socket, data.connection_id)
    } catch {
      fail('浏览器握手响应无效，请重新连接')
    }
  }
  socket.addEventListener('error', handleError)
  socket.addEventListener('close', handleClose)
  return { disconnect }
}

/** 确认当前连接的输入状态，不能把过期连接的应答用于新窗口。 */
async function setInput(connectionId, enabled, options) {
  const body = { connection_id: connectionId, input_enabled: enabled }
  const result = await apiPost(`${root}/control`, body, options)
  if (result?.connection_id !== connectionId || result.input_enabled !== enabled) {
    throw new Error('浏览器观看连接已失效，请重新连接')
  }
}

export const sandboxBrowserApi = {
  start: (options) => apiPost(`${root}/start`, {}, options),
  openViewer,
  setInput
}
