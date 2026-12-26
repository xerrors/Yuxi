/** 执行状态只来自该事件关联的轮次；接收和投递不等于执行完成。 */
export function executionLabel(event) {
  if (event.recipient) return '已发送'
  if (event.sender) return '已收件'
  if (event.execution_status === 'running' && event.run_status === 'pending') return '排队中'
  const status = {
    running: '处理中', waiting: '等待中',
    cancelling: '取消中', completed: '处理结束', failed: '执行失败', cancelled: '已取消'
  }[event.execution_status]
  if (status) return status
  if (event.input_status === 'cancelled') return '已取消'
  return event.input_id ? '排队中' : '等待处理'
}

/** 优先展示本事件的执行等待；未消费事件才受本会话队列影响。 */
export function waitingReason(event, queue = {}) {
  if (event.sender || event.recipient) return ''
  if (event.execution_status === 'waiting') {
    return { answer: '等待你的回答', approval: '等待你的审批', cooperation: '等待协作任务完成' }[event.waiting_for] || '等待当前工作继续'
  }
  if (event.execution_status === 'running' && event.run_status === 'pending') return '等待调度'
  if (event.input_id && event.input_status !== 'pending') return ''
  if (queue.paused) return '会话队列已暂停，等待用户继续'
  if (queue.active_turn_status === 'cancelling') return '当前工作正在取消清理'
  if (queue.active_turn_status === 'waiting' && queue.waiting_for !== 'cooperation') return '当前工作正在等待回答或审批'
  if (event.error) return ''
  if (queue.active_turn_status) return '等待当前工作完成后按序执行'
  return event.input_id ? '等待队列调度' : '等待后台投递'
}

/** 相邻且确认为同一 GitHub 讨论的来信可以折叠。 */
export function groupLetters(events) {
  const groups = []
  for (const event of events) {
    const last = groups.at(-1)
    if (event.subject && last?.subject === event.subject) last.events.push(event)
    else groups.push({ key: event.inbox_id, subject: event.subject, events: [event] })
  }
  return groups
}

/** 只展示来信的处理状态或直接回复。 */
export function outcome(event) {
  if (event.failure_stage || event.error || event.execution_status === 'failed') return event.error || '执行失败'
  if (event.execution_status === 'waiting') return waitingReason(event)
  if (event.notified) return event.reply || '已在对话中答复'
  return executionLabel(event)
}
