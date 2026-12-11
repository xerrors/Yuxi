export function newScheduledAgentRequestId() {
  return (
    globalThis.crypto?.randomUUID?.() ||
    `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
  )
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
