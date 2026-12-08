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
    complete(key) {
      requestIds.delete(key)
    }
  }
}

export function isUnknownSaveResult(error) {
  if (error?.status == null) return true
  const status = Number(error.status)
  return !Number.isInteger(status) || status === 408 || status >= 500
}

export function createScheduledAgentAutosave({
  persist,
  onPersisted,
  onState,
  delay = 600
}) {
  let timer = null
  let latest = null
  let drain = null
  let lastSaved = null
  const uncertainFields = new Set()
  let editor = 0
  let revision = 0
  let state = 'idle'

  function publish(nextState, error = '') {
    state = nextState
    onState({ state: nextState, saving: nextState === 'saving', error })
  }

  function clearTimer() {
    if (timer === null) return
    clearTimeout(timer)
    timer = null
  }

  async function save(saveRequest, currentEditor) {
    publish('saving')
    const baseline =
      lastSaved && lastSaved.baseline === saveRequest.baseline
        ? lastSaved.payload
        : saveRequest.baseline || {}
    const payload = Object.fromEntries(Object.entries(saveRequest.payload).filter(
      ([key, value]) => uncertainFields.has(key) || value !== baseline[key]
    ))
    try {
      if (Object.keys(payload).length) {
        const savedJob = await persist({ jobId: saveRequest.jobId, payload })
        if (editor !== currentEditor) return false
        if (savedJob?.id !== saveRequest.jobId) throw new Error('保存响应的任务编号不匹配')
        lastSaved = { baseline: saveRequest.baseline, payload: saveRequest.payload }
        uncertainFields.clear()
        onPersisted(savedJob)
      }
      if (saveRequest.revision === revision) publish('saved')
      return true
    } catch (error) {
      if (editor !== currentEditor) return false
      if (isUnknownSaveResult(error)) {
        for (const key of Object.keys(payload)) uncertainFields.add(key)
      }
      if (saveRequest.revision === revision) {
        latest = saveRequest
        publish('error', `${error.message || '自动保存失败'}，请重试后再离开`)
      }
      return false
    }
  }

  function canLeave() {
    return state !== 'error' && state !== 'invalid'
  }

  async function drainSaves() {
    const currentEditor = editor
    while (editor === currentEditor) {
      clearTimer()
      if (!latest) return canLeave()

      const saveRequest = latest
      latest = null
      if (!(await save(saveRequest, currentEditor)) && (!latest || state === 'error')) return false
    }
    return false
  }

  function flush() {
    clearTimer()
    if (drain) return drain
    const currentDrain = drainSaves()
    drain = currentDrain
    const releaseDrain = () => {
      if (drain === currentDrain) drain = null
    }
    currentDrain.then(releaseDrain, releaseDrain)
    return currentDrain
  }

  function queue({ payload, error, baseline }, selectedJobId) {
    clearTimer()
    revision += 1
    if (error || !payload) {
      latest = null
      publish('invalid')
      return
    }
    latest = {
      payload,
      baseline,
      jobId: selectedJobId,
      revision
    }
    publish('dirty')
    timer = setTimeout(() => void flush(), delay)
  }

  function leaveEditor() {
    editor += 1
    clearTimer()
    latest = null
    drain = null
    lastSaved = null
    uncertainFields.clear()
    publish('idle')
  }

  return { flush, leaveEditor, queue }
}
