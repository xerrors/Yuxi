import { apiDelete, apiGet, apiPost, apiRequest } from './base'

/** 读写回执共用计划投影要求。 */
function isPlan(job) {
  if (!job?.id || typeof job.enabled !== 'boolean') return false

  const textFields = ['id', 'name', 'prompt', 'agent_slug']
  if (!textFields.every((key) => typeof job[key] === 'string')) return false
  if (!job.at && !job.cron_expression) return false

  const optionalTextFields = [
    'at',
    'ends_at',
    'cron_expression',
    'next_run_at',
    'next_run_at_local',
    'timezone',
    'check_script_path'
  ]
  if (!optionalTextFields.every((key) => job[key] == null || typeof job[key] === 'string')) {
    return false
  }

  const triggerLimit = job.max_trigger_count
  return triggerLimit == null || (Number.isInteger(triggerLimit) && triggerLimit > 0)
}

function requireSavedPlan(job) {
  if (!isPlan(job)) throw new Error('保存响应缺少计划信息')
  return job
}

/** 用户 Agent 定时任务 API。 */
export const scheduledAgentApi = {
  async list() {
    const result = await apiGet('/api/scheduled-tasks')
    if (!Array.isArray(result?.jobs) || !result.jobs.every(isPlan)) throw new Error('计划任务列表响应格式无效')
    return result
  },
  history(jobId, { limit = 10, offset = 0, kind = 'all' } = {}) {
    const query = new URLSearchParams({ limit, offset })
    if (kind !== 'all') query.set('kind', kind)
    return apiGet(`/api/scheduled-tasks/${encodeURIComponent(jobId)}/runs?${query}`)
  },
  create: (payload) => apiPost('/api/scheduled-tasks', payload).then(requireSavedPlan),
  update: (jobId, payload) =>
    apiRequest(`/api/scheduled-tasks/${jobId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload)
    }).then(requireSavedPlan),
  runNow: (jobId, requestId) =>
    apiPost(`/api/scheduled-tasks/${jobId}/run-now`, { request_id: requestId }),
  remove: (jobId) => apiDelete(`/api/scheduled-tasks/${jobId}`)
}
