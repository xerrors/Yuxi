import { apiDelete, apiGet, apiPost, apiRequest } from './base'

/** 读写回执共用计划投影要求。 */
function isPlan(job) {
  if (!job?.id || typeof job.enabled !== 'boolean' ||
    !['id', 'name', 'prompt', 'agent_slug'].every(key => typeof job[key] === 'string') ||
    !['at', 'ends_at', 'cron_expression', 'next_run_at', 'next_run_at_local', 'timezone']
      .every(key => job[key] == null || typeof job[key] === 'string')) return false

  return Boolean(job.at || job.cron_expression) &&
    (job.check_script_path == null || typeof job.check_script_path === 'string') &&
    (job.max_trigger_count == null || (Number.isInteger(job.max_trigger_count) && job.max_trigger_count > 0))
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
  history: (jobId, { limit = 10, offset = 0, kind = 'all' } = {}) =>
    apiGet(`/api/scheduled-tasks/${encodeURIComponent(jobId)}/runs?limit=${limit}&offset=${offset}${kind === 'all' ? '' : `&kind=${encodeURIComponent(kind)}`}`),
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
