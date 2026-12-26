import { onScopeDispose, ref, shallowRef } from 'vue'
import { agentApi } from '@/apis/agent_api'

/** 列表和阅读区各自取消过期请求。翻页追加到当前列表或原信下的往来，刷新失败保留上次结果。 */
export function useAssistantMailPage(query) {
  const page = shallowRef({})
  const loading = ref(false)
  const error = ref('')
  let request
  let paged = false

  function cancel() {
    request?.abort()
    loading.value = false
  }

  function clear() {
    cancel()
    error.value = ''
    page.value = {}
    paged = false
  }

  async function read(cursor) {
    cancel()
    const controller = request = new AbortController()
    loading.value = true
    error.value = ''
    try {
      const params = { ...query.value, cursor }
      const result = await agentApi.getAssistantInbox(params, controller.signal)
      if (controller.signal.aborted) return
      if (cursor) {
        const previous = params.inbox_id ? page.value.correspondence : page.value
        const next = params.inbox_id ? result.correspondence : result
        next.events = [...previous.events, ...next.events]
      }
      page.value = result
      paged = Boolean(cursor)
    } catch (cause) {
      if (controller.signal.aborted) return
      if ([401, 403, 404, 410].includes(cause.status)) clear()
      error.value = cause.message || '无法读取信件'
    } finally {
      if (request === controller) loading.value = false
    }
  }

  onScopeDispose(cancel)
  return { page, loading, error, read, cancel, clear, get paged() { return paged } }
}
