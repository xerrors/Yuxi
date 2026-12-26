/** 事件身份和展示事实只取自授权来源，模型信封不参与界面解析。 */
export function buildInputEventPresentation(message) {
  const origin = message.type === 'human' ? message.input_origin : null
  if (origin?.kind !== 'inbox' && origin?.kind !== 'wakeup') return null

  const inbox = origin.kind === 'inbox'
  return {
    kind: origin.kind,
    label: inbox ? '收件事件' : '内部唤醒',
    source: inbox ? 'Inbox' : '后台预约',
    title: origin.title || (inbox ? '收到一条事件' : '助理已唤醒'),
    content: origin.content || ''
  }
}
