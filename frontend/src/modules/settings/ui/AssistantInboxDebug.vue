<script setup>
import { reactive, ref, watch } from 'vue'
import { Send } from '@lucide/vue'
import { agentApi } from '@/apis/agent_api'

const form = reactive({ title: '', content: '' })
const errors = reactive({ title: '', content: '' })
const limits = { title: 160, content: 12000 }
const submitting = ref(false)
const requestId = ref('')
const submitError = ref('')
const accepted = ref(false)
const titleInput = ref(null)
const contentInput = ref(null)

/** 在表单边界指出空白与超长字段，服务端仍执行最终校验。 */
function validate(field) {
  const limit = limits[field]
  const text = form[field].trim()
  const label = field === 'title' ? '事件标题' : '事件内容'
  // 与接收模型一致，去掉首尾空白后按 Unicode 码点计数；草稿按原样提交。
  if (!text) errors[field] = `请输入${label}。`
  else if ([...text].length > limit) errors[field] = `${label}不能超过 ${limit} 字。`
  else errors[field] = ''
  return !errors[field]
}

watch(() => [form.title, form.content], () => {
  // 错误随纠正消退，避免失焦时按钮移位而吞掉首次点击。
  if (errors.title) validate('title')
  if (errors.content) validate('content')
  requestId.value = ''
  accepted.value = false
  submitError.value = ''
}, { flush: 'sync' })

/** 生成 UUIDv4，不依赖仅安全上下文提供的 randomUUID。 */
function createRequestId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

/** 同一份草稿重试沿用接收身份，明确接收成功后才重置表单。 */
async function submitEvent() {
  if (submitting.value) return
  const validTitle = validate('title')
  const validContent = validate('content')
  if (!validTitle || !validContent) {
    const invalidInput = validTitle ? contentInput : titleInput
    invalidInput.value?.focus()
    return
  }
  submitting.value = true
  submitError.value = ''
  accepted.value = false
  try {
    requestId.value ||= createRequestId()
    await agentApi.submitAssistantInboxDebug({ ...form, request_id: requestId.value })
    form.title = ''
    form.content = ''
    accepted.value = true
  } catch (error) {
    submitError.value = error.message || '投递失败，请重试。'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <section class="inbox-debug settings-page" aria-labelledby="inbox-debug-heading">
    <header class="settings-header">
      <div class="settings-header-copy">
        <h2 id="inbox-debug-heading" class="settings-section-title">模拟投递事件</h2>
        <p class="settings-section-description">事件进入你的助理收件箱，由助理按当前状态处理。模型暂不可用时仍可接收。</p>
      </div>
    </header>
    <form novalidate @submit.prevent="submitEvent">
      <div class="inbox-field">
        <div class="field-heading">
          <label for="inbox-debug-title">事件标题</label>
          <span class="field-limit">最多 {{ limits.title }} 字</span>
        </div>
        <a-input id="inbox-debug-title" ref="titleInput" v-model:value="form.title" :disabled="submitting" :aria-invalid="!!errors.title" :aria-describedby="errors.title ? 'inbox-debug-title-error' : undefined" placeholder="例如：本周资料已更新" @blur="validate('title')" />
        <p v-if="errors.title" id="inbox-debug-title-error" class="field-error">{{ errors.title }}</p>
      </div>
      <div class="inbox-field">
        <div class="field-heading">
          <label for="inbox-debug-content">事件内容</label>
          <span class="field-limit">最多 {{ limits.content }} 字</span>
        </div>
        <a-textarea id="inbox-debug-content" ref="contentInput" v-model:value="form.content" :rows="6" :disabled="submitting" :aria-invalid="!!errors.content" :aria-describedby="errors.content ? 'inbox-debug-content-error' : undefined" placeholder="填写希望助理接收的事件信息" @blur="validate('content')" />
        <p v-if="errors.content" id="inbox-debug-content-error" class="field-error">{{ errors.content }}</p>
      </div>
      <p v-if="submitError" class="field-error" role="alert">{{ submitError }}</p>
      <p v-if="accepted" class="inbox-accepted" role="status">事件已接收。</p>
      <a-button type="primary" html-type="submit" :loading="submitting"><template #icon><Send :size="14" aria-hidden="true" /></template>{{ submitError ? '重试投递' : '投递给我的助理' }}</a-button>
    </form>
  </section>
</template>

<style scoped>
.inbox-debug { box-sizing: border-box; width: min(640px, 100%); padding: 20px 24px; color: var(--color-text); }
.inbox-debug form { display: flex; flex-direction: column; align-items: flex-start; gap: 16px; }
.inbox-field { display: flex; flex-direction: column; gap: 8px; width: 100%; }
.inbox-field label { font-size: 13px; font-weight: 600; }
.field-heading { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
.field-limit { color: var(--color-text-secondary); font-size: 12px; }
.field-error { margin: 0; color: var(--color-error-700); font-size: 12px; line-height: 1.5; }
.inbox-accepted { margin: 0; color: var(--color-success-700); font-size: 13px; line-height: 1.5; }
</style>
