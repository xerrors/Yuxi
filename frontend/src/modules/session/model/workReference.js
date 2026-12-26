import { formatMentionToken } from './mention_token.js'

const kinds = { task: '事项', inbox: '收件' }

/** 编号用于定位。标题仅作显示，编码后不会被再次解释为指令或其他提及。 */
export function formatWorkReference({ kind, id, title }) {
  if (!Object.hasOwn(kinds, kind) || typeof id !== 'string' || !/^[a-zA-Z0-9_-]{1,64}$/.test(id)) return ''
  return formatMentionToken('work', `${kind}:${id} ${encodeURIComponent(title || kinds[kind])}`)
}

/** 仅识别事项和收件引用，路径和链接由拥有资源的页面决定。 */
export function parseWorkReference(value) {
  const match = /^(task|inbox):([a-zA-Z0-9_-]{1,64}) (\S+)$/.exec(value)
  if (!match) return null
  const [, kind, id, label] = match
  try {
    return { kind, id, title: decodeURIComponent(label) || kinds[kind] }
  } catch {
    return null
  }
}

/** 助理页在当前面板打开引用。普通会话没有面板时，按收件编号跳转到原件。 */
export function openWorkReference(element, detail, router) {
  const event = new CustomEvent('open-work-reference', { detail, bubbles: true, cancelable: true })
  if (element.dispatchEvent(event) && detail.kind === 'inbox') {
    void router.push({ name: 'AgentManageComp', query: { tab: 'assistant', inbox_id: detail.id } })
  }
}
