/** 使用安全随机数产生符合接口要求的 UUID，包括非安全 HTTP 页面。 */
export function newScheduledAgentRequestId() {
  if (globalThis.crypto.randomUUID) return globalThis.crypto.randomUUID()
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

export function createRetriableRequestIds(createRequestId = newScheduledAgentRequestId) {
  const requestIds = new Map()
  return {
    get(key) {
      const requestId = requestIds.get(key) || createRequestId()
      requestIds.set(key, requestId)
      return requestId
    },
    has(key) {
      return requestIds.has(key)
    },
    complete(key) {
      requestIds.delete(key)
    }
  }
}

export function isUnknownRequestResult(error) {
  if (error?.status == null) return true
  const status = Number(error.status)
  return !Number.isInteger(status) || status === 408 || status >= 500
}

/** 只发送编辑过的字段，以及上次请求已发送但结果待确认的字段。 */
export function scheduledAgentPatch(baseline, payload, uncertainFields = new Set()) {
  return Object.fromEntries(Object.entries(payload).filter(
    ([key, value]) => uncertainFields.has(key) || value !== baseline[key]
  ))
}
