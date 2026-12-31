import { computed, ref, toValue, watch } from 'vue'
import { agentApi } from '@/apis'

/** 一次读取完整协作摘要，状态查询不读取 checkpoint。 */
export function useSessionCooperation({ threadId, enabled, watchSources = [], onSnapshot, loadSummary = (id) => agentApi.getCooperationSummary(id) }) {
  const tree = ref(null)
  const error = ref('')
  const loading = ref(false)
  // 隐藏视图可保留协作树，切换主会话或登录身份必须清空它。
  const owner = computed(() => [threadId.value, ...watchSources.map(toValue)])
  let generation = 0
  const refresh = async () => {
    if (!threadId.value || !enabled.value || loading.value) return
    const current = generation
    const id = threadId.value
    loading.value = true
    try {
      const response = await loadSummary(id)
      if (current !== generation) return
      tree.value = response
      error.value = ''
      void onSnapshot?.(response.sessions || [])
    } catch (failure) {
      if (current === generation) error.value = failure.message || '协作状态读取失败'
    } finally {
      if (current === generation) loading.value = false
    }
  }
  watch(
    [owner, enabled],
    ([current, active], [previous], cleanup) => {
      loading.value = false
      if (current !== previous) {
        tree.value = null
        error.value = ''
      }
      if (!threadId.value || !active) return
      const timer = setInterval(refresh, 3000)
      cleanup(() => {
        generation += 1
        clearInterval(timer)
      })
      void refresh()
    },
    { immediate: true }
  )
  return {
    sessions: computed(() => tree.value?.sessions || []),
    error,
    refresh
  }
}
