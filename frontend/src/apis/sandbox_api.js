import { apiGet, apiPost } from './base'

export const sandboxApi = {
  get: (options) => apiGet('/api/user/sandbox', options),
  start: (options) => apiPost('/api/user/sandbox/start', {}, options),
  rebuild: (rebuildToken) => apiPost('/api/user/sandbox/rebuild', { rebuild_token: rebuildToken }),
  diskUsage: () => apiPost('/api/user/sandbox/disk-usage')
}
