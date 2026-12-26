import { watch } from 'vue'

/** 只在读取范围仍有效时串行刷新。读取失败保留现有快照并等下一轮。 */
export function useRefreshPolling(scope, refresh, interval = 2000) {
  watch(scope, (key, _, onCleanup) => {
    if (!key) return
    let active = true
    let timer
    const poll = async () => {
      try {
        await refresh(key)
      } catch {
        // 业务读取函数决定如何展示错误。
      }
      if (active && scope() === key) timer = setTimeout(poll, interval)
    }
    timer = setTimeout(poll, interval)
    onCleanup(() => {
      active = false
      clearTimeout(timer)
    })
  }, { immediate: true })
}
