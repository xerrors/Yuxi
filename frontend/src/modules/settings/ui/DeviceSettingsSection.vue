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
                  <component
                    :is="device.icon"
                    :size="20"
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
  </section>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ArrowUpRight, RefreshCw } from '@lucide/vue'
import { deviceAppearance } from '@/shared/lib/deviceAppearance'
import { devicesApi } from '@/apis/devices_api'

const grantScope = '首次登录或重新授权时，默认授权本人全部设备与能力，可在 aBridge 中调整范围。'
const data = ref(null)
const devices = computed(() =>
  (data.value?.devices || []).map((device) => ({ ...device, ...deviceAppearance(device) }))
)
const loading = ref(false)
const loadError = ref('')
let devicesRequest = 0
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
  flex-shrink: 0;
  color: var(--gray-700);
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
