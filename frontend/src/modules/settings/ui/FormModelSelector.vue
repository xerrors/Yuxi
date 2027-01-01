<template>
  <ModelSelectorComponent
    :model_spec="value"
    :model-type="modelType"
    :placeholder="placeholder ?? placeholders[modelType]"
    :size="size === 'default' ? 'small' : size"
    :disabled="disabled"
    @select-model="handleSelect"
  />
</template>

<script setup>
import ModelSelectorComponent from '@/modules/agents/ui/ModelSelectorComponent.vue'

const placeholders = { embedding: '请选择嵌入模型', rerank: '请选择重排序模型' }

defineProps({
  modelType: { type: String, required: true },
  value: { type: String, default: '' },
  placeholder: String,
  size: { type: String, default: 'small' },
  disabled: { type: Boolean, default: false }
})
const emit = defineEmits(['update:value', 'change'])

/** 保留表单的双向绑定和 change 事件契约。 */
function handleSelect(value) {
  emit('update:value', value)
  emit('change', value)
}
</script>
