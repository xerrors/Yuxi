import { getToolCallId, parseToolCallArgs, parseToolCallResult, getToolCallStatus } from './toolCallProjection.js'

export const COOPERATION_ACTIONS = {
  create_session: '创建',
  submit_input: '提交工作至',
  send_message: '发送消息至',
  cancel_turn: '停止',
  wait: '等待',
  wait_sessions: '等待',
  wait_inputs: '等待',
  get_result: '查看结果',
  list_sessions: '查看会话'
}

/** 新等待结果带恢复原因，旧记录只有超时标记。 */
export function getCooperationWaitReason(call) {
  const name = getToolCallId(call)
  if (!['wait', 'wait_inputs', 'wait_sessions'].includes(name)) return ''
  const result = parseToolCallResult(call)
  if (name === 'wait') return result?.reason || ''
  return result?.wait_timed_out ? 'timeout' : ''
}

/** 旧协作工具的历史回执使用 session_id。 */
export function cooperationThreadId(item) {
  return item?.thread_id || item?.session_id
}

/** 当前成员优先，目录回执补充跨树会话的标题和轮次，旧任务沿用派发回执的 ID。 */
export const collectCooperationContext = (messages, members) => {
  const sessions = [...members]
  const created = []
  const tasks = new Map()
  for (const message of messages) {
    for (const call of message.tool_calls || []) {
      const id = getToolCallId(call)
      if (!(id in COOPERATION_ACTIONS)) continue
      const result = parseToolCallResult(call)
      if (id === 'list_sessions') {
        sessions.push(...(result?.sessions || []))
        continue
      }
      if (id === 'create_session' && cooperationThreadId(result)) created.push(result)
      for (const item of [result, ...(result?.results || [])]) {
        const threadId = cooperationThreadId(item)
        if (item?.input_id && threadId) tasks.set(item.input_id, threadId)
      }
    }
  }
  // 仅当前授权目录可刷新消息上的名称，历史工具回执只用于解析工具自身。
  const memberNames = new Map(members.map(member => [member.session_id, member.name || member.title]))
  return { sessions: sessions.concat(created), tasks, memberNames }
}

/** 按精确会话 ID 刷新已加载的双向链接，保留消息原件及跳转的运行身份。 */
export function withCurrentSessionNames(message, memberNames) {
  if (!memberNames || !message) return message
  if (message.type === 'created-session') {
    const name = memberNames.get(message.session.id)
    return name && name !== message.session.name ? { ...message, session: { ...message.session, name } } : message
  }
  const origin = message.input_origin
  if (origin?.kind !== 'session' || !origin.target) return message
  const name = memberNames.get(origin.target.session_id)
  if (!name || name === origin.label) return message
  return { ...message, input_origin: { ...origin, label: name, target: { ...origin.target, name } } }
}

/** 历史 target 可能是路径。只有明确的会话 ID 才能打开会话。 */
export const getCooperationToolTargets = (call, { sessions, tasks }) => {
  const id = getToolCallId(call)
  const args = parseToolCallArgs(call)
  const result = parseToolCallResult(call)
  const threadId = cooperationThreadId(result) || args.thread_id
  let targets
  if (id === 'wait') {
    targets = (result?.results || []).filter(cooperationThreadId)
    if (!targets.length && (threadId || args.target)) {
      targets = [{ thread_id: threadId, target: args.target }]
    }
  } else if (id === 'wait_inputs') {
    targets = (args.input_ids || []).map((inputId) => ({
      thread_id: result?.results?.find((item) => item.input_id === inputId)?.session_id || tasks.get(inputId)
    }))
  } else if (id === 'get_result') {
    const member = sessions.find((item) => args.turn_id && item.turn_id === args.turn_id)
    targets = [{ thread_id: threadId || tasks.get(args.input_id) || cooperationThreadId(member) }]
  } else if (id === 'wait_sessions') targets = (args.targets || []).map((target) => ({ target }))
  else targets = [{
    thread_id: threadId, target: args.target, title: result?.title || args.title || result?.name || args.name,
    path: result?.path
  }]

  return targets.map((target) => {
    const explicitId = cooperationThreadId(target)
    const candidate = explicitId || target.target
    const label = target.title || target.name || target.path || ''
    if (typeof candidate !== 'string' || !candidate) return { sessionId: undefined, name: label }
    if (candidate.startsWith('/')) return { sessionId: undefined, name: candidate }
    const session = sessions.find((member) => cooperationThreadId(member) === candidate)
    const knownId = explicitId || session || /^[0-9a-f-]{36}$/i.test(candidate)
    return {
      sessionId: knownId ? candidate : undefined,
      name: session?.title || session?.name || label
    }
  })
}

/** 只合并相邻、同动作同状态的协作调用，正文、推理与错误始终保留边界。 */
export function groupCooperationEntries(entries) {
  const grouped = []
  for (const entry of entries) {
    const name = entry.type === 'tool' ? getToolCallId(entry.toolCall) : ''
    if (!(name in COOPERATION_ACTIONS)) {
      grouped.push(entry)
      continue
    }
    const status = getToolCallStatus(entry.toolCall)
    const waitReason = getCooperationWaitReason(entry.toolCall)
    const previous = grouped.at(-1)
    if (previous?.type === 'cooperation' && previous.name === name && previous.status === status &&
        previous.waitReason === waitReason &&
        !['error', 'incomplete'].includes(status) && !['list_sessions', 'wait'].includes(name)) {
      previous.toolCalls.push(entry.toolCall)
    } else {
      grouped.push({ type: 'cooperation', key: entry.key, name, status, waitReason, toolCalls: [entry.toolCall] })
    }
  }
  return grouped
}
