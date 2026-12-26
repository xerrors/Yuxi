const RUN_STATUS_LABELS = {
  checking: '检查中',
  dispatching: '提交中',
  submitted: '已提交',
  queued: '排队中',
  dispatched: '已派发',
  pending: '等待中',
  running: '运行中',
  completed: '已完成',
  skipped: '已跳过',
  failed: '失败',
  rejected: '已拒绝',
  cancelled: '已取消',
  waiting: '等待处理',
  cancelling: '取消中',
  interrupted: '已中断'
}

/** 计划的最近一次执行与历史列表共用同一套状态。 */
export function runStatusLabel(run) {
  return RUN_STATUS_LABELS[run.status] || run.status
}

/** 按执行结果区分错误、跳过与正常状态。 */
export function runStatusTone(run) {
  if (run.status === 'completed') return 'success'
  if (['failed', 'rejected', 'cancelled', 'interrupted'].includes(run.status)) return 'danger'
  if (run.status === 'skipped') return 'warning'
  return 'active'
}
