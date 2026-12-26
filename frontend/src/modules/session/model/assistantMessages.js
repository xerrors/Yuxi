import { normalizeServerUtcForCompare } from './sessionTime.js'

/** 仅根据完整来源识别助理系统输入，不从正文或用户元数据猜测。 */
function isAssistantInternalInputSource(source) {
  if (source?.source === 'cooperation' && source.channel === 'internal') return true
  return typeof source?.external_id === 'string' && Boolean(source.external_id.trim()) && (
    (source.source === 'assistant_wakeup' && source.channel === 'internal') ||
    (source.source === 'assistant_inbox' && ['inbox', 'debug'].includes(source.channel)) ||
    (source.source === 'scheduled_agent' && source.channel === 'worker')
  )
}

/** 只有网页输入由队列补充气泡，渠道私聊由收件记录展示。 */
export function isAssistantWebInput(input) {
  return input.source !== 'assistant_channel' && !isAssistantInternalInputSource(input)
}

/** 助理队列状态不计后台唤醒等内部输入。 */
export function visibleQueueInputs(state, assistant) {
  const inputs = state?.queuedInputs || []
  return assistant ? inputs.filter(input => !isAssistantInternalInputSource(input)) : inputs
}

/** 把助理对话接口的气泡还原成主聊天消息，不再从完整轨迹里筛选。 */
export function conversationItemsToMessages(items) {
  return (items || []).map((item, index) => {
    const base = {
      id: item.id,
      run_id: item.run_id,
      turn_id: item.turn_id,
      created_at: item.created_at,
      cursor: item.cursor,
      refresh: item.refresh,
      source_message_id: item.source_message_id,
      source_index: item.source_index ?? index,
      reasoning_content: '',
      tool_calls: [],
      phase: null
    }
    if (item.type === 'assistant_mail') {
      return { ...base, type: 'assistant-mail', letter: item }
    }
    if (item.type === 'created_session') {
      const session = { ...item.session, name: item.session.name || '新对话' }
      return { ...base, type: 'created-session', content: '', session, extra_metadata: {} }
    }
    const human = item.role === 'user'
    const content = Array.isArray(item.content) ? item.content : []
    return {
      ...base,
      type: human ? 'human' : 'ai',
      content: content.filter((part) => part.type === 'input_text' || part.type === 'output_text').map((part) => part.text).join(''),
      parts: item.parts,
      image_urls: content.filter((part) => part.type === 'input_image').map((part) => part.image_url),
      input_id: item.input_id,
      inbox_id: item.inbox_id,
      incoming_status: item.status,
      delivery_status: item.delivery_status,
      delivery: item.delivery,
      message_type: item.message_type,
      extra_metadata: { input_id: item.input_id, run_id: item.run_id, attachments: item.attachments || [] }
    }
  }).sort(compareConversationItems)
}

// 服务端 UTC 时间可以省略小数。补齐微秒后再比较，避免整秒晚于同秒内的发送。
function compareConversationTimes(left, right) {
  if (!left || !right) return Number(!left) - Number(!right)
  return normalizeServerUtcForCompare(left).localeCompare(normalizeServerUtcForCompare(right))
}

/** 同一条交付的多段内容保持发送顺序。排序使用服务端的收件时间与稳定游标。 */
export function compareConversationItems(left, right) {
  if (left.cursor && right.cursor) {
    return compareConversationTimes(left.created_at, right.created_at) ||
      left.cursor.localeCompare(right.cursor) || left.source_index - right.source_index
  }
  return left.source_message_id - right.source_message_id || left.source_index - right.source_index
}

/** 按消息顺序穿插终态提示。同一时刻先展示交付，未确认的本地输入仍在末尾。 */
export function conversationGroups(messages, runs) {
  const noticeTime = run => run.timing?.finished_at || run.timing?.created_at
  const notices = runs
    .filter(run => ['failed', 'cancelled', 'interrupted', 'cancel_requested'].includes(run.status))
    .sort((a, b) => compareConversationTimes(noticeTime(a), noticeTime(b)) || a.id.localeCompare(b.id))
  const groups = []
  let next = 0
  const appendNotice = () => groups.push({ run: notices[next++], messages: [], status: 'finished' })
  for (const message of messages) {
    const pending = !message.cursor && message.source_message_id == null
    while (next < notices.length && (pending || compareConversationTimes(noticeTime(notices[next]), message.created_at) < 0)) {
      appendNotice()
    }
    groups.push({ displayKey: message.displayKey || message.id, messages: [message], status: 'finished' })
  }
  while (next < notices.length) appendNotice()
  return groups
}

/** 公网媒体只接受明确的 HTTP/HTTPS 描述，不把远程地址当作工作区路径。 */
export function isRemoteMediaPart(part) {
  // 服务端 str.strip() 将 Unicode White_Space 和 U+001C–U+001F 视为空白。
  // eslint-disable-next-line no-control-regex
  const nonBlankName = /[^\p{White_Space}\u001c-\u001f]/u
  if (!['image', 'audio', 'video'].includes(part?.type) || part.path !== undefined ||
      typeof part.name !== 'string' || !nonBlankName.test(part.name) ||
      typeof part.url !== 'string' || !part.url) return false
  let codePoints = 0
  for (const character of part.url) {
    codePoints++
    if (codePoints > 8192 || /\p{White_Space}/u.test(character) || character.charCodeAt(0) < 32) return false
  }
  try {
    const url = new URL(part.url)
    return ['http:', 'https:'].includes(url.protocol) && Boolean(url.hostname) && !url.username && !url.password
  } catch {
    return false
  }
}

const deliveryStatus = { queued: '待发送', retrying: '正在重试', sent: '已送达', failed: '发送失败', unknown: '送达状态未知' }
const incomingStatus = { received: '待处理', queued: '排队中', cancelled: '已取消', unbound: '渠道已解绑', failed: '暂未提交' }

/** 一个发送调用可能展开多段，首段显示共同的来源和送达状态。 */
export function assistantDeliveryLabel(message) {
  const delivery = message?.delivery
  if (!delivery || message.source_index !== 0) return ''
  if (!delivery.target) {
    return delivery.source === 'feishu' ? ['来自飞书', incomingStatus[message.incoming_status]].filter(Boolean).join(' · ') : ''
  }
  const status = deliveryStatus[delivery.status]
  if (delivery.target === 'feishu') return ['飞书', status].filter(Boolean).join(' · ')
  if (delivery.source === 'feishu') return ['飞书 → 网页', status].filter(Boolean).join(' · ')
  return delivery.status === 'failed' ? status : ''
}
