import { githubLinkFor } from './assistantGithub.js'
import { workboardTime } from './assistantWorkboard.js'
import { runStatusLabel, runStatusTone } from './scheduleRun.js'

const resourceTypes = { task: '事项', schedule: '计划任务', thread: '对话', input: '委派任务', wakeup: '跟进预约', github: 'GitHub', inbox: '收件' }

export const workboardStatusLabels = {
  todo: '待开始', doing: '进行中', waiting: '等待中', done: '已完成', cancelled: '已取消',
  enabled: '已启用', active: '已启用', paused: '已暂停', ended: '已结束', pending: '待执行', submitted: '已投递',
  completed: '已完成', running: '运行中', in_progress: '进行中', queued: '排队中', failed: '失败', idle: '空闲', cancelling: '取消中',
  skipped: '检查后跳过',
  dispatching: '待投递', dispatch_failed: '投递失败', dispatch_cancelled: '已撤回', checking: '检查中',
  check_failed: '检查失败', check_skipped: '检查后跳过', check_cancelled: '已取消检查', requires_action: '待处理',
  unavailable: '状态暂不可用', available: '可查看', disabled: '已暂停', blocked: '受阻'
}

const githubConditions = { terminal: '关闭或合并', closed: '关闭', merged: '合并' }

/** 关联入口在各视图使用相同名称，无法读取的记录只显示资源种类。 */
export function resourceTypeLabel(resource) {
  return resourceTypes[resource.type] || '资源'
}

/** 关联资源只展示实际任务和用户预约的进展。 */
export function resourceStatusLabel(resource) {
  return workboardStatusLabels[resource.status] || '状态未知'
}

/** 分开呈现站内入口和各仓库，跟进预约已有独立区域。组内保留源文件顺序。 */
export function relatedResourceGroups(item, links) {
  const groups = {
    task: { label: '相关事项', entries: [] },
    other: { label: '关联资源', entries: [] }
  }
  const repositories = new Map()
  for (const resource of item.resources || []) {
    if (resource.type === 'wakeup') continue
    const repo = githubLinkFor(resource, links)?.repository
    if (repo) {
      if (!repositories.has(repo)) repositories.set(repo, { label: repo, repository: true, entries: [] })
      repositories.get(repo).entries.push(resource)
    } else {
      const group = resource.type === 'task' ? 'task' : 'other'
      groups[group].entries.push(resource)
    }
  }
  return [...Object.values(groups), ...repositories.values()].filter(group => group.entries.length)
}

/** 工作台时区内的当天只显示时分，跨年时保留完整日期。 */
function resourceTime(value, timezone, today) {
  const full = workboardTime(value, timezone)
  const [day, time] = full.split(' ')
  if (day === today && time) return time
  return day.slice(0, 4) === today.slice(0, 4) ? full.slice(5) : full
}

/** 计划的启停状态与最近一次执行各自独立。 */
export function resourceMetadata(resource, timezone, today) {
  const details = []
  const time = value => resourceTime(value, timezone, today)
  const { kind, next_run_at: next, last_run: run } = resource
  if (resource.due) details.push({ text: `${time(resource.due)} 到期` })
  if (kind === 'github_watch') details.push({ text: `${githubConditions[resource.condition_when] || '发生指定变化'}时继续` })
  if (kind === 'input_terminal') details.push({ text: '委派结束时继续' })
  if (next) {
    const label = kind === 'input_terminal' ? '等待截止' : kind === 'github_watch' ? '下次检查' : '下次运行'
    details.push({ text: `${label} ${time(next)}`, title: workboardTime(next, timezone) })
  }
  if (run?.status) details.push({ text: `最近一次 ${runStatusLabel(run)}`, tone: runStatusTone(run) })
  const errors = [resource.error, run?.error].filter(Boolean)
  return { details, errors: [...new Set(errors)] }
}
