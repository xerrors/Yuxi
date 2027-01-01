import { ref } from 'vue'
import { modelProviderApi } from '@/apis/system_api'

/** 嵌入模型状态只属于当前展开的目录。 */
export function useModelStatus() {
  const statusMap = ref({})

  const getStatusIcon = (key) => {
    const status = statusMap.value[key]
    if (!status) return '○'
    if (status.status === 'available') return '✓'
    if (status.status === 'unavailable') return '✗'
    if (status.status === 'error') return '⚠'
    return '○'
  }

  const getStatusClass = (key) => {
    return statusMap.value[key]?.status || ''
  }

  const getStatusTooltip = (key) => {
    const status = statusMap.value[key]
    if (!status) return '状态未知'
    const text =
      { available: '可用', unavailable: '不可用', error: '错误' }[status.status] || '未知'
    return `${text}: ${status.message || '无详细信息'}`
  }

  const checkV2Statuses = async (models, onCleanup) => {
    const batch = statusMap.value
    onCleanup?.(() => { statusMap.value = {} })
    for (const { spec } of models || []) {
      let status
      try {
        status = (await modelProviderApi.getModelStatusBySpec(spec)).data
      } catch {
        status = { spec, status: 'error', message: '检查失败' }
      }
      if (batch !== statusMap.value) return
      if (status) batch[spec] = status
    }
  }

  return {
    getStatusIcon,
    getStatusClass,
    getStatusTooltip,
    checkV2Statuses
  }
}
