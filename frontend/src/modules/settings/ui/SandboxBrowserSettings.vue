<template>
  <div
    v-if="(browserAction && status !== 'unavailable') || saving"
    class="sandbox-browser"
    role="group"
    aria-label="沙盒浏览器 aBridge 授权"
  >
    <div class="sandbox-browser-summary">
      <h3 class="settings-form-label">aBridge 浏览器授权</h3>
      <span class="settings-section-description" role="status">{{ stateLabel }}</span>
      <p v-if="readError || error" class="sandbox-browser-error" role="alert">
        {{ readError || error }}
      </p>
    </div>
    <a-button v-if="readError" size="small" :loading="loading" @click="refresh">重试</a-button>
    <a-button
      v-else-if="needsApproval || saving"
      size="small"
      :loading="saving"
      :disabled="!canApprove"
      @click="confirmAuthorization"
    >
      {{ actionLabel }}
    </a-button>
    <a-modal
      v-model:open="confirming"
      :title="renew ? '重新授权 aBridge 操作沙盒浏览器？' : '授权 aBridge 操作沙盒浏览器？'"
      :ok-text="startLabel ? actionLabel : '确认授权'"
      cancel-text="取消"
      :ok-button-props="{ disabled: !canApprove }"
      @ok="authorize"
    >
      <p v-if="startLabel">确认后将先{{ startLabel }}，运行环境就绪后再授权。</p>
      <p>
        将此浏览器绑定到你的 aBridge
        账号。已获访问权限的智能体可以唤醒沙盒、读取页面并操作已登录的网站。
      </p>
      <p>
        首次连接默认允许 Yuxi 访问账号下的全部设备和能力。已有授权范围保持不变，可在 aBridge
        中调整或撤销。
      </p>
    </a-modal>
  </div>
</template>

<script setup>
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { devicesApi } from '@/apis/devices_api'
import { sandboxApi } from '@/apis/sandbox_api'

const props = defineProps({
  environment: { type: Object, required: true },
  startLabel: { type: String, required: true },
  refreshEnvironment: { type: Function, required: true },
  disabled: Boolean
})
const emit = defineEmits(['environment-changed', 'busy'])
const status = ref(null)
const loading = ref(false)
const saving = ref(false)
const confirming = ref(false)
const readError = ref('')
const error = ref('')
const controller = new AbortController()
const request = { signal: controller.signal }
const browserAction = computed(() => props.environment.actions.browser)
const authorized = computed(() => status.value === 'authorized')
const needsApproval = computed(() => ['not_authorized', 'reauthorize'].includes(status.value))
const renew = computed(() => authorized.value || status.value === 'reauthorize')
const canApprove = computed(
  () =>
    !props.disabled &&
    browserAction.value?.enabled &&
    !loading.value &&
    !saving.value &&
    (authorized.value || needsApproval.value)
)
const actionLabel = computed(() => {
  if (!props.startLabel) return renew.value ? '重新授权' : '授权 aBridge 操作浏览器'
  return (
    props.startLabel +
    (props.environment.state === 'paused' ? ' ' : '') +
    (renew.value ? '并重新授权' : '并授权')
  )
})
const stateLabel = computed(() => {
  if (saving.value) return '正在授权…'
  if (browserAction.value?.reason) return browserAction.value.reason
  if (loading.value && status.value == null) return '正在读取状态…'
  const labels = {
    not_authorized: '未授权',
    authorized: props.environment.state === 'paused' ? '已授权，使用时自动唤醒' : '已授权',
    reauthorize: '需要重新授权',
    paused: '设备授权已暂停，请在 aBridge 管理',
    revoked: '设备授权已撤销，请在 aBridge 管理'
  }
  return labels[status.value] || '状态未确认'
})

async function refresh() {
  if (props.disabled || !browserAction.value?.enabled || loading.value || saving.value) return
  loading.value = true
  readError.value = ''
  try {
    status.value = (await devicesApi.getSandboxBrowser(request)).status
  } catch (failure) {
    if (controller.signal.aborted) return
    status.value = null
    readError.value = failure.message || '沙盒浏览器授权状态读取失败'
  } finally {
    loading.value = false
  }
}

async function confirmAuthorization() {
  if (!canApprove.value) return
  const vm = await props.refreshEnvironment()
  await nextTick()
  if (!controller.signal.aborted && vm?.actions.browser?.enabled) confirming.value = true
}

async function authorize() {
  if (!canApprove.value || !confirming.value) return
  confirming.value = false
  saving.value = true
  emit('busy', true)
  error.value = ''
  try {
    // 运行中直接提交确认的实例。启动后只接受同代实例，首次创建为第 1 代。
    const current = props.environment
    const vm = current.actions.start?.enabled ? await sandboxApi.start(request) : current
    const token = vm.actions.browser?.token
    if (
      vm.state !== 'running' ||
      !vm.actions.browser?.enabled ||
      !token ||
      vm.generation !== (current.generation || 1)
    ) {
      throw new Error('原沙盒尚未就绪或已重建，请刷新后重试')
    }
    status.value = (await devicesApi.authorizeSandboxBrowser(token, request)).status
  } catch (failure) {
    if (controller.signal.aborted) return
    error.value =
      failure.response?.data?.detail?.code === 'sandbox_service_unsupported'
        ? '此环境需要升级浏览器客户端，请联系管理员'
        : failure.message || '沙盒浏览器授权失败'
  } finally {
    saving.value = false
    emit('busy', false)
    if (!controller.signal.aborted) emit('environment-changed')
  }
}

watch(() => props.environment, refresh, { immediate: true })
watch([() => props.environment.state, () => browserAction.value?.token], () => {
  confirming.value = false
})
onUnmounted(() => {
  controller.abort()
  emit('busy', false)
})

// 只读刷新不进入来宾。远端登记仍在但本地绑定丢失时，允许从环境菜单修复。
defineExpose({ authorized, confirmAuthorization })
</script>

<style scoped>
.sandbox-browser {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  flex-wrap: wrap;
}

.sandbox-browser-summary {
  flex: 1;
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 12px;
  min-width: 0;
}
.sandbox-browser-summary h3,
.sandbox-browser-summary .settings-section-description {
  margin: 0;
}

.sandbox-browser-error {
  flex-basis: 100%;
  margin: 0;
  color: var(--color-error-text);
}
</style>
