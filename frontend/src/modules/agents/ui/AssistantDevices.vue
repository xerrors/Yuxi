<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { FolderOpen, Globe, Monitor, MousePointer2, Terminal } from '@lucide/vue'
import { devicesApi } from '@/apis/devices_api'
import { deviceAppearance, deviceStatusLabel } from '@/shared/lib/deviceAppearance'

defineEmits(['browser'])
const capabilityIcons = [
  { key: 'screen', icon: Monitor, label: '查看屏幕' },
  { key: 'input', icon: MousePointer2, label: '键鼠控制' },
  { key: 'shell', icon: Terminal, label: '执行命令' },
  { key: 'files', icon: FolderOpen, label: '文件访问' },
  { key: 'browser', icon: Globe, label: '浏览器操作' }
]
const browserId = ref(null)
const browserError = ref(false)
const result = ref(null)
const failed = ref(false)
const request = new AbortController()
const devices = computed(() => (result.value?.devices || []).map(device => {
  const { icon, platformLabel, capabilityKeys, inferred } = deviceAppearance(device)
  const abilities = capabilityIcons.filter(({ key }) => capabilityKeys.includes(key)).map(({ key, icon, label }) => ({
    key, icon, label: inferred ? `平台支持${label}，授权未确认` : label
  }))
  return {
    ...device,
    icon,
    platformLabel,
    abilities,
    sandbox: device.kind === 'browser' && !!browserId.value && device.id === browserId.value
  }
}))

/** 每次打开资料卡读取本人授权设备，关闭卡片时取消请求。 */
async function loadDevices() {
  failed.value = false
  try {
    result.value = await devicesApi.list({ signal: request.signal })
    if (devices.value.some(device => device.kind === 'browser')) await loadBinding()
  } catch {
    if (!request.signal.aborted) failed.value = true
  }
}

/** 优先匹配绑定 ID。旧版接口只返回状态，名称唯一时才提供本人浏览器入口。 */
async function loadBinding() {
  browserError.value = false
  try {
    const binding = await devicesApi.getSandboxBrowser({ signal: request.signal })
    browserId.value = binding.device_id
    if (!binding.device_id && ['authorized', 'paused'].includes(binding.status)) {
      const matches = devices.value.filter(device => device.kind === 'browser' && device.name === '沙盒浏览器')
      if (matches.length === 1) browserId.value = matches[0].id
    }
  } catch {
    if (!request.signal.aborted) browserError.value = true
  }
}

onMounted(loadDevices)
onUnmounted(() => request.abort())
</script>

<template>
  <section class="profile-devices" aria-label="我的设备">
    <h3>我的设备 <span v-if="devices.length" class="count">{{ devices.length }}</span></h3>
    <p v-if="failed" role="alert">设备读取失败。<button type="button" @click="loadDevices">重试</button></p>
    <p v-else-if="!result" role="status">正在读取设备…</p>
    <p v-else-if="result.state === 'not_configured'">尚未配置设备服务</p>
    <p v-else-if="result.state === 'login_required'">需要授权。<RouterLink :to="{ name: 'workspace', query: { tab: 'devices' } }">前往设备与运行环境</RouterLink></p>
    <p v-else-if="!devices.length">暂无授权设备</p>
    <ul v-else aria-label="已授权设备">
      <li v-for="device in devices" :key="device.id">
        <component
          :is="device.sandbox ? 'button' : 'div'" class="device-row"
          :type="device.sandbox ? 'button' : undefined"
          :title="device.sandbox ? '打开沙盒浏览器' : device.name"
          @click="device.sandbox && $emit('browser')"
        >
          <span
            class="device-icon" role="img"
            :class="{ online: device.status === 'online', paused: device.paused }"
            :aria-label="`${device.platformLabel} · ${deviceStatusLabel(device)}`"
            :title="deviceStatusLabel(device)"
          >
            <component :is="device.icon" :size="16" aria-hidden="true" />
          </span>
          <span class="device-name">{{ device.name }}</span>
          <span
            v-for="ability in device.abilities" :key="ability.key"
            class="capability" role="img" :aria-label="ability.label" :title="ability.label"
          >
            <component :is="ability.icon" :size="15" aria-hidden="true" />
          </span>
        </component>
      </li>
    </ul>
    <p v-if="browserError" role="alert">沙盒浏览器识别失败。<button type="button" @click="loadBinding">重试</button></p>
  </section>
</template>

<style scoped>
h3 { display: flex; align-items: baseline; gap: 8px; font: inherit; font-size: 14px; color: var(--color-text); margin: 0 0 6px; }
:is(a, button):focus-visible { outline: 2px solid var(--main-color); }
.count { font-size: 12px; color: var(--color-text-tertiary); font-variant-numeric: tabular-nums; }
/* 负外边距让行背景与悬浮反馈延伸到卡片内缘，文字仍与分组标题对齐。 */
ul { max-height: min(210px, 32vh); overflow: auto; scrollbar-width: thin; list-style: none; margin: 0 -8px; padding: 0; }
.device-row { display: flex; align-items: center; gap: 8px; width: 100%; min-height: 32px; padding: 4px 8px; color: var(--color-text); text-align: left; text-decoration: none; border-radius: var(--radius-control); transition: background-color .16s ease; }
button.device-row { border: 0; background: transparent; font: inherit; cursor: pointer; }
button.device-row:hover { background: var(--gray-100); }
button.device-row:active { background: var(--gray-150); }
/* 行在滚动容器内，焦点环向内收，避免被 overflow 裁掉。 */
.device-row:focus-visible { outline-offset: -2px; }
.device-icon, .capability { display: inline-flex; flex: none; color: var(--color-text-tertiary); }
.capability { color: var(--gray-500); }
.device-icon { position: relative; margin-inline-end: 2px; }
.device-icon::after {
  content: '';
  position: absolute;
  right: -2px;
  bottom: -2px;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--gray-400);
  box-shadow: 0 0 0 1.5px var(--color-bg-elevated);
}
.device-icon.online::after { background: var(--color-success-500); }
.device-icon.paused::after { background: var(--color-warning-500); }
.device-name { flex: 1; min-width: 0; font-size: 13px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
p { margin: 0; font-size: 12px; line-height: 1.65; color: var(--color-text-secondary); }
p :is(button, a) { padding: 0; border: 0; background: transparent; color: var(--main-700); font: inherit; text-decoration: underline; cursor: pointer; }
@media (prefers-reduced-motion: reduce) {
  .device-row { transition: none; }
}
</style>
