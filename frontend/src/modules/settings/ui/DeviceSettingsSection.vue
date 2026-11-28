<template>
  <section class="settings-page device-settings" aria-labelledby="workspace-devices-title">
    <div>
      <header class="device-header">
        <h2 id="workspace-devices-title" class="settings-section-title">我的设备</h2>
        <div class="device-actions">
          <a-button
            type="text"
            class="lucide-icon-btn"
            :loading="loading"
            title="刷新设备"
            aria-label="刷新设备"
            @click="loadDevices"
          >
            <template #icon><RefreshCw :size="16" aria-hidden="true" /></template>
          </a-button>
          <a-button
            v-if="managementUrl"
            class="lucide-icon-btn"
            :href="managementUrl"
            :title="grantScope"
            :aria-description="grantScope"
            target="_blank"
            rel="noopener noreferrer"
          >
            进入 aBridge
            <ArrowUpRight :size="14" aria-hidden="true" />
          </a-button>
        </div>
      </header>
      <div :aria-busy="loading">
        <div v-if="loading && !data" class="device-loading" role="status" aria-label="正在加载设备">
          <ul class="device-list device-skeleton" aria-hidden="true">
            <li v-for="row in 3" :key="row">
              <a-skeleton
                active
                :avatar="{ shape: 'square', size: 24 }"
                :title="{ width: '48%' }"
                :paragraph="{ rows: 1, width: '24%' }"
              />
              <span class="device-skeleton-status" />
            </li>
          </ul>
        </div>
        <div v-else-if="loadError" role="alert" class="device-error">
          {{ loadError }} <a-button size="small" @click="loadDevices">重试</a-button>
        </div>
        <template v-else-if="data">
          <a-alert
            v-if="data.state === 'not_configured'"
            type="info"
            message="尚未配置设备服务，请联系管理员。"
            show-icon
          />
          <a-alert
            v-else-if="data.state === 'login_required'"
            type="info"
            :message="`使用 Yuxi 账户登录 aBridge，确认对 Yuxi 的连接授权后刷新设备。${grantScope}`"
            show-icon
          />
          <template v-else>
            <p v-if="!data.devices.length" class="settings-section-description">暂无授权设备</p>
            <ul v-else class="device-list" aria-label="我的设备">
              <li v-for="device in devices" :key="device.id">
                <div class="device-identity">
                  <img
                    v-if="device.icon"
                    :src="device.icon"
                    class="device-icon"
                    :alt="device.platformLabel"
                  />
                  <Monitor
                    v-else
                    class="device-icon"
                    role="img"
                    :aria-label="device.platformLabel"
                  />
                  <strong :title="device.platformLabel">{{ device.name }}</strong>
                </div>
                <span
                  class="device-status"
                  :class="{
                    'is-online': !device.paused && device.status === 'online',
                    'is-paused': device.paused
                  }"
                >
                  <span class="device-status-dot" aria-hidden="true" />
                  {{ device.paused ? '已暂停' : device.status === 'online' ? '在线' : '离线' }}
                </span>
              </li>
            </ul>
          </template>
        </template>
      </div>
    </div>

    <section v-if="userStore.isSuperAdmin" class="device-config">
      <button
        ref="configButton"
        class="device-config-toggle"
        type="button"
        :aria-expanded="editing"
        aria-controls="device-config-fields"
        :disabled="saving"
        @click="toggleConfig"
      >
        <Settings2 :size="15" aria-hidden="true" /> 实例配置
        <ChevronDown :size="14" class="config-chevron" aria-hidden="true" />
      </button>
      <div id="device-config-fields" :aria-busy="configLoading">
        <template v-if="editing">
          <div v-if="configLoading" role="status">正在读取配置…</div>
          <div v-if="configError" role="alert" class="device-error">
            {{ configError }} <a-button size="small" @click="startEditing">重试</a-button>
          </div>
          <div v-else-if="option" class="settings-service-fields">
            <div
              v-for="field in option.params.fields"
              :key="field.key"
              class="settings-service-field"
            >
              <label :for="`abridge-${field.key}`" class="settings-form-label">{{
                field.label
              }}</label>
              <a-select
                v-if="field.type === 'boolean'"
                :id="`abridge-${field.key}`"
                :aria-label="field.label"
                :value="String(draftValue[field.key])"
                :options="[
                  { value: 'true', label: '允许' },
                  { value: 'false', label: '不允许' }
                ]"
                :disabled="saving"
                :open="active && editing ? undefined : false"
                @update:value="draftValue[field.key] = $event === 'true'"
              />
              <a-input
                v-else
                :id="`abridge-${field.key}`"
                v-model:value="draftValue[field.key]"
                :aria-label="field.label"
                :placeholder="field.environment"
                :title="field.help"
                :disabled="saving"
                allow-clear
              />
            </div>
          </div>
          <div v-if="option" class="device-actions config-actions">
            <a-button size="small" :disabled="saving" @click="closeConfig(true)">取消</a-button>
            <a-button type="primary" size="small" :loading="saving" @click="saveConfig"
              >保存</a-button
            >
          </div>
        </template>
      </div>
    </section>
  </section>
</template>

<script setup>
import { computed, nextTick, onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import { ArrowUpRight, ChevronDown, Monitor, RefreshCw, Settings2 } from '@lucide/vue'
import { deviceAppearance } from '@/shared/lib/deviceAppearance'
import { devicesApi } from '@/apis/devices_api'
import { configOptionsApi } from '@/apis/system_api'
import { useUserStore } from '@/modules/identity'

defineProps({ active: { type: Boolean, default: true } })

const userStore = useUserStore()
const grantScope = '首次登录或重新授权时，默认授权本人全部设备与能力，可在 aBridge 中调整范围。'
const data = ref(null)
const devices = computed(() =>
  (data.value?.devices || []).map((device) => ({ ...device, ...deviceAppearance(device) }))
)
const loading = ref(false)
const loadError = ref('')
let devicesRequest = 0
const option = ref(null)
const configButton = ref(null)
const configLoading = ref(false)
const configError = ref('')
const editing = ref(false)
const draftValue = ref({})
const saving = ref(false)
const managementUrl = computed(() => {
  try {
    const url = new URL(data.value?.management_url)
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password
      ? url.href
      : ''
  } catch {
    return ''
  }
})

/** 刷新时保留已读设备，失败时清除旧列表，避免将旧状态当作最新结果。 */
async function loadDevices() {
  const request = ++devicesRequest
  loading.value = true
  loadError.value = ''
  try {
    const result = await devicesApi.list()
    if (request === devicesRequest) data.value = result
  } catch (error) {
    if (request === devicesRequest) {
      data.value = null
      loadError.value = error.message || '读取设备失败，请重试'
    }
  } finally {
    if (request === devicesRequest) loading.value = false
  }
}

/** 展开管理员配置时读取当前值，地址留空表示沿用部署配置。 */
async function startEditing() {
  editing.value = true
  if (option.value || configLoading.value) return
  configLoading.value = true
  configError.value = ''
  try {
    const result = await configOptionsApi.getOptions()
    option.value = result.options.find((item) => item.key === 'abridge_options')
    if (!option.value) throw new Error('未找到设备服务配置，请联系管理员')
    draftValue.value = Object.fromEntries(
      option.value.params.fields.map((field) => [
        field.key,
        option.value.value?.[field.key] ??
          (field.type === 'boolean' ? option.value.effective_value?.[field.key] : undefined) ??
          field.default ??
          ''
      ])
    )
  } catch (error) {
    configError.value = error.message || '读取配置失败'
  } finally {
    configLoading.value = false
  }
}

/** 收起配置时保留草稿，展开时按需读取。 */
function toggleConfig() {
  if (editing.value) {
    editing.value = false
    return
  }
  return startEditing()
}

/** 结束编辑，下次打开时重新读取服务器配置。 */
function closeConfig(restoreFocus) {
  editing.value = false
  option.value = null
  draftValue.value = {}
  if (restoreFocus) nextTick(() => configButton.value?.focus())
}

/** 保存地址覆盖值，留空时继续读取环境变量。 */
async function saveConfig(event) {
  const submitButton = event?.currentTarget
  saving.value = true
  try {
    const fields = Object.fromEntries(
      option.value.params.fields.map((field) => [
        field.key,
        field.type === 'boolean'
          ? draftValue.value[field.key]
          : draftValue.value[field.key]?.trim() || ''
      ])
    )
    await configOptionsApi.updateOption('abridge_options', fields)
  } catch (error) {
    message.error(error.message || '保存设备服务配置失败')
    return
  } finally {
    saving.value = false
  }
  const restoreFocus = submitButton && submitButton === submitButton.ownerDocument.activeElement
  closeConfig(restoreFocus)
  message.success('设备服务配置已保存')
  await loadDevices()
}

onMounted(loadDevices)
</script>

<style scoped lang="less">
.device-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  min-height: 32px;
  margin-bottom: 12px;

  .settings-section-title {
    margin: 0;
  }
}

.device-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.device-config {
  container: settings-services / inline-size;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border-surface);
}
.device-config-toggle {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 36px;
  padding: 4px 0;
  background: transparent;
  border: 0;
  color: var(--color-text-secondary);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.device-config-toggle:hover,
.device-config-toggle[aria-expanded='true'] {
  color: var(--color-text);
}
.config-chevron {
  margin-left: auto;
}
.device-config-toggle[aria-expanded='true'] .config-chevron {
  transform: rotate(180deg);
}
.config-actions {
  margin-top: 12px;
  justify-content: flex-end;
}
.device-error {
  color: var(--color-error-700);
  overflow-wrap: anywhere;
}
.device-list {
  list-style: none;
  padding: 0;
  margin: 0;
  border-top: 1px solid var(--border-surface);
}
.device-list li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-height: 52px;
  padding: 10px 0;
  color: var(--color-text);
  overflow-wrap: anywhere;
}
.device-list li + li {
  border-top: 1px solid var(--border-surface);
}
.device-list li > :first-child {
  min-width: 0;
}
.device-list li > :last-child {
  flex-shrink: 0;
}
.device-identity {
  display: flex;
  align-items: center;
  gap: 12px;

  strong {
    font-size: 14px;
    font-weight: 500;
  }
}
.device-icon {
  width: 24px;
  height: 24px;
  flex-shrink: 0;
  object-fit: contain;
}
.device-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--gray-600);
  font-size: 12px;
  font-weight: 600;
  line-height: 20px;
  white-space: nowrap;

  &.is-online {
    color: var(--color-success-900);
  }

  &.is-paused {
    color: var(--color-warning-900);
  }
}
.device-status-dot {
  width: 7px;
  height: 7px;
  flex-shrink: 0;
  border-radius: 50%;
  background: currentColor;
}
.device-skeleton li {
  min-height: 52px;
}
.device-skeleton :deep(.ant-skeleton-header) {
  vertical-align: middle;
  padding-right: 12px;
}
.device-skeleton :deep(.ant-skeleton-title) {
  height: 14px;
  margin: 0 0 8px;
}
.device-skeleton :deep(.ant-skeleton-content .ant-skeleton-title + .ant-skeleton-paragraph) {
  margin: 0;
}
.device-skeleton :deep(.ant-skeleton-paragraph li) {
  height: 12px;
  min-height: 0;
  padding: 0;
}
.device-skeleton-status {
  width: 28px;
  height: 12px;
  border-radius: 4px;
  background: var(--gray-100);
}
@media (prefers-reduced-motion: reduce) {
  .device-skeleton :deep(.ant-skeleton-content *::after),
  .device-skeleton :deep(.ant-skeleton-avatar::after) {
    animation: none;
  }
}
</style>
