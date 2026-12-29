import { defineStore } from 'pinia'
import { computed, ref, toValue, watch } from 'vue'
import { modelProviderApi } from '@/apis/system_api'
import { useUserStore } from '@/modules/identity'

const useDirectories = defineStore('modelDirectories', () => {
  const user = useUserStore()
  const directories = ref(new Map())
  watch(() => user.accessIdentity, () => { directories.value = new Map() }, { flush: 'sync' })

  const load = async (type, refresh) => {
    const scope = directories.value
    const current = scope.get(type)
    if (current?.pending) return current.pending
    if (!refresh && current) return current.data

    // 迟到的成功和失败都不能替换新目录，也不能让旧身份读取新身份的结果。
    const settle = (response, error) => {
      if (scope !== directories.value) return {}
      const latest = scope.get(type)
      if (latest?.pending !== pending) return latest?.pending ?? latest?.data ?? {}
      if (!response?.success) {
        scope.delete(type)
        throw error ?? new Error('模型目录请求失败')
      }
      const data = response.data || {}
      scope.set(type, { data })
      return data
    }
    const pending = modelProviderApi.getV2Models(type).then(settle, (error) => settle(null, error))
    scope.set(type, { pending, data: current?.data })
    return pending
  }
  const read = (type) => directories.value.get(type)
  const invalidate = (type) => directories.value.delete(type)
  return { load, read, invalidate }
})

/** 使指定类型的模型目录缓存失效，下一次加载重新请求后端。 */
export const invalidateModelDirectory = (modelType = 'chat') => {
  useDirectories().invalidate(modelType)
}

/** 展开菜单时读取最新配置，选中模型和消息栏解析别名时复用同一份目录。 */
export function useModelDirectory(modelType = 'chat') {
  const directories = useDirectories()
  const load = ({ refresh = false } = {}) => directories.load(toValue(modelType), refresh)
  const entry = computed(() => directories.read(toValue(modelType)))
  const data = computed(() => entry.value?.data || {})
  const loading = computed(() => Boolean(entry.value?.pending))

  // 先按 spec 精确匹配；退而匹配唯一 model_id，避免跨供应商误用别名。
  const resolveDisplayName = ({ spec, modelId } = {}) => {
    if (!spec && !modelId) return ''
    const models = Object.values(data.value).flatMap((provider) => provider.models || [])
    if (spec) {
      const hit = models.find((model) => model.spec === spec)
      if (hit?.display_name) return hit.display_name
    }
    if (modelId) {
      const hits = models.filter((model) => model.model_id === modelId)
      if (hits.length === 1 && hits[0].display_name) return hits[0].display_name
    }
    return ''
  }

  return { load, data, loading, resolveDisplayName }
}
