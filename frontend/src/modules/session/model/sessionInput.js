import { agentApi } from '@/apis'
import { parseMentionText } from './mention_utils.js'

/** 生成提交身份，同一份失败请求的重试复用该身份。 */
export function createInputRequestId() {
  return globalThis.crypto?.randomUUID?.() || `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

/** 只有新网页输入抢在 POST 前出现时才反查回执。队列和对话共用查询，任一回执都能完成提交。 */
function postInput(api, threadId, draft, policy) {
  const post = api.sendThreadMessage(threadId, draft.data)
  if (!policy.confirmReceipt) return post
  let confirm, lookup
  const accepted = Promise.race([post, new Promise(resolve => { confirm = resolve })])
  // 提交失败由发送方恢复草稿或保留重试，不能让它阻断持久记录的展示。
  const settled = accepted.then(() => true, () => true)
  const check = async () => {
    try {
      const receipt = await api.getSessionReceipt(threadId, draft.data.idempotency_key)
      if (receipt.input_id) confirm(receipt)
    } catch (error) {
      if (error.status === 404) return false
    }
    return settled
  }
  draft.confirmReceipt = async () => {
    // 404 只能排除发起查询前已读到的输入。查询期间到达的另一份快照仍要核对。
    while (lookup) {
      if (await lookup) return
    }
    lookup = Promise.race([settled, check()])
    if (!await lookup) lookup = null
  }
  return accepted
}

/** 拥有输入准备、回执、乐观展示和重试；编辑器通过生命周期回调消费草稿。 */
export function createSessionInput({ runtime, onPrepared, onAccepted, onRejected }) {
  const send = async (threadId, draft, { retry = false } = {}) => {
    const original = runtime.pendingSends[threadId]
    if (original?.submitting || original && !retry || retry && !original) return false
    const frozen = original || {
      ...draft,
      images: draft.images.map((item) => ({ ...item })),
      attachments: draft.attachments.map((item) => ({ ...item })),
      data: {
        query: draft.text,
        mcps: [...new Set(parseMentionText(draft.text)
          .filter((segment) => segment.kind === 'mention' && segment.type === 'mcp')
          .map((segment) => segment.value))],
        idempotency_key: createInputRequestId(),
        attachment_file_ids: draft.attachments.map((item) => item.id),
        image_content: draft.images.length ? draft.images.map((item) => item.imageUrl) : null,
        model_spec: draft.modelSpec,
        tool_approval_mode: draft.toolApprovalMode,
        mode: draft.mode
      }
    }
    const { text, images, attachments, data } = frozen
    const state = runtime.getThreadState(threadId)
    const policy = runtime.inputPolicyFor(threadId)
    const hadActiveRun = Boolean(state.activeRunId && (state.isStreaming || state.cooperationWaiting))
    const clientKey = data.idempotency_key
    const message = {
      id: clientKey, type: 'human', role: 'user', content: text,
      created_at: new Date().toISOString(), delivery_status: 'sending',
      message_type: images.length ? 'multimodal_image' : 'text',
      image_urls: images.map((item) => item.imageUrl),
      extra_metadata: { input_id: clientKey, attachments }
    }
    frozen.submitting = true
    runtime.pendingSends[threadId] = frozen
    // 提交本身也是运行事实消费者；隐藏最后一个阅读视图不能中断回执收敛。
    const releaseSubmission = runtime.observeThread(threadId, {})
    const sessionApi = runtime.sessionApiFor?.(threadId) || agentApi
    let accepted = false
    try {
      let receipt
      if (retry) {
        // 未知结果可能已经进入对话，先核对原请求，避免重试又插入一条临时消息。
        try {
          receipt = await sessionApi.getSessionReceipt(threadId, clientKey)
        } catch (error) {
          if (error.status !== 404) throw error
        }
        if (!runtime.isCurrentThreadState(threadId, state)) return false
      }
      if (!receipt) {
        state.pendingInterrupt = null
        if (!hadActiveRun && policy.startRun) {
          runtime.resetThreadExecution(threadId)
          state.pendingInputId = clientKey
          state.optimisticInputs[clientKey] = [message]
          state.isStreaming = true
        } else if (!hadActiveRun || policy.showOptimisticWhileRunning) {
          state.optimisticInputs[clientKey] = [message]
        } else {
          state.queuedInputs.push({ input_id: clientKey, status: 'sending', content: text, message })
        }
        if (!original) onPrepared?.(threadId, frozen)
        receipt = await postInput(sessionApi, threadId, frozen, policy)
      }
      if (!receipt.input_id) throw new Error('Public API 未返回 input_id')
      accepted = true
      // 旧身份的服务端接收仍然成立，但不能消费新身份的草稿或重开观察。
      if (!runtime.isCurrentThreadState(threadId, state)) return false
      delete runtime.pendingSends[threadId]
      const inputId = receipt.input_id
      delete state.optimisticInputs[clientKey]
      state.queuedInputs = state.queuedInputs.filter((item) => item.input_id !== clientKey)
      const delivered = policy.isDelivered({ runtime, threadId, inputId })
      if (!delivered) {
        const acceptedMessage = {
          ...message, id: policy.startRun ? inputId : clientKey, delivery_status: 'queued',
          extra_metadata: { input_id: inputId, attachments: attachments.map((item) => ({ ...item, input_id: inputId })) }
        }
        const queued = state.queuedInputs.find(item => item.input_id === inputId)
        if (queued) queued.message = acceptedMessage
        else state.queuedInputs.push({ input_id: inputId, status: 'pending', kind: data.mode,
          content: text, created_at: message.created_at, message: acceptedMessage })
        if (!hadActiveRun || policy.showOptimisticWhileRunning) state.optimisticInputs[inputId] = [acceptedMessage]
        if (!hadActiveRun && policy.startRun) {
          state.pendingInputId = inputId
          if (policy.clearStreamingAfterAccepted) state.isStreaming = false
        }
        runtime.startInputMonitor(threadId, inputId)
      }
      await onAccepted?.(threadId, frozen)
      return true
    } catch (error) {
      if (!runtime.isCurrentThreadState(threadId, state)) return false
      const rejected = !accepted && error.status >= 400 && error.status < 500 && error.status !== 429
      if (rejected) delete runtime.pendingSends[threadId]
      if (!accepted) {
        state.queuedInputs = state.queuedInputs.filter((item) => item.input_id !== clientKey)
        delete state.optimisticInputs[clientKey]
        if (!hadActiveRun && policy.resetOnRejected) {
          state.isStreaming = false
          state.pendingInputId = null
          runtime.resetThreadExecution(threadId)
        }
      }
      await onRejected?.(threadId, frozen, error, { accepted, restore: Boolean(rejected) })
      return false
    } finally {
      const pending = runtime.pendingSends[threadId]
      if (pending?.data.idempotency_key === clientKey) {
        delete pending.confirmReceipt
        pending.submitting = false
      }
      releaseSubmission()
    }
  }
  return { send }
}
