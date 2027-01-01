export const createEmptyKnowledgeBaseForm = (embeddingModel = '') => ({
  name: '',
  description: '',
  embedding_model_spec: embeddingModel,
  kb_type: '',
  chunk_preset_id: DEFAULT_CHUNK_PRESET_ID,
  additional_params: {}
})

export const createParamValues = (fields = []) =>
  Object.fromEntries(
    fields.map((field) => [
      field.key,
      'default' in field ? field.default : field.type === 'boolean' ? false : ''
    ])
  )

export const selectKnowledgeBaseType = (form, type, typeInfo) => ({
  ...form,
  kb_type: type,
  additional_params: createParamValues(typeInfo?.create_params?.options)
})

export const validateKnowledgeBaseConfig = (form, typeInfo) => {
  if (!String(form?.name || '').trim()) return '请输入知识库名称'
  if (typeInfo?.requires_embedding_model && !form?.embedding_model_spec) {
    return '请选择嵌入模型'
  }

  for (const field of typeInfo?.create_params?.options || []) {
    const value = form?.additional_params?.[field.key]
    if (
      field.required &&
      (value === undefined || value === null || (typeof value === 'string' && !value.trim()))
    ) {
      return `请填写${field.label || field.key}`
    }
    if (field.type === 'number' && typeof value === 'number') {
      if (field.min !== undefined && value < field.min)
        return `${field.label || field.key}不能小于${field.min}`
      if (field.max !== undefined && value > field.max)
        return `${field.label || field.key}不能大于${field.max}`
    }
  }
  return ''
}

export const buildKnowledgeBaseRequest = (form, typeInfo, shareConfig, defaultEmbeddingModel) => {
  const additionalParams = {}
  for (const field of typeInfo?.create_params?.options || []) {
    const value = form.additional_params[field.key]
    additionalParams[field.key] = typeof value === 'string' ? value.trim() : value
  }

  const request = {
    name: form.name.trim(),
    description: form.description?.trim() || '',
    kb_type: form.kb_type,
    additional_params: additionalParams,
    share_config: shareConfig
  }
  if (typeInfo?.requires_embedding_model) {
    request.embedding_model_spec = form.embedding_model_spec || defaultEmbeddingModel
    request.additional_params.chunk_preset_id = form.chunk_preset_id || DEFAULT_CHUNK_PRESET_ID
  }
  return request
}
import { DEFAULT_CHUNK_PRESET_ID } from './chunkUtils.js'
