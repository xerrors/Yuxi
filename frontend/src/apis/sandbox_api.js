import { apiGet, apiPost } from './base'

export const sandboxApi = {
  get: () => apiGet('/api/user/sandbox'),
  rebuild: (rebuildToken) => apiPost('/api/user/sandbox/rebuild', { rebuild_token: rebuildToken }),
  diskUsage: () => apiPost('/api/user/sandbox/disk-usage')
}
