import { apiGet, apiPost } from './base'

export const devicesApi = {
  list: (options) => apiGet('/api/devices', options),
  getSandboxBrowser: (options) => apiGet('/api/devices/sandbox-browser', options),
  authorizeSandboxBrowser: (browserToken, options) =>
    apiPost('/api/devices/sandbox-browser/authorize', { browser_token: browserToken }, options)
}
