<template>
  <section class="sandbox-settings" aria-label="运行环境">
    <div class="settings-header sandbox-header">
      <div class="settings-header-copy sandbox-state-row">
        <h2 class="settings-section-title">运行环境</h2>
        <span
          class="sandbox-state-value"
          :class="`is-${statePresentation.tone}`"
          :title="stateTitle"
          aria-live="polite"
        >
          <component :is="statePresentation.icon" :size="14" aria-hidden="true" />
          <span>{{ statePresentation.label }}</span>
        </span>
        <span v-if="sessionScoped" class="sandbox-scope" :title="stateTitle">会话独立</span>
        <span v-if="timingText" class="sandbox-timing">{{ timingText }}</span>
      </div>
      <div class="settings-header-actions">
        <a-button
          v-if="status?.actions.start"
          size="small"
          :loading="starting"
          :disabled="!status.actions.start.enabled || browserBusy || rebuilding || diskLoading"
          @click="startSandbox"
        >
          {{ startLabel }}
        </a-button>
        <a-button
          class="settings-card-refresh sandbox-icon-button lucide-icon-btn"
          type="text"
          :loading="loading"
          title="刷新环境状态"
          aria-label="刷新环境状态"
          @click="refresh"
        >
          <template #icon><RefreshCw :size="16" /></template>
        </a-button>
        <ActionDropdown
          v-if="status?.actions.rebuild"
          v-model:open="menuOpen"
          :width="144"
          align="end"
        >
          <template #trigger
            ><a-button
              class="sandbox-icon-button lucide-icon-btn"
              type="text"
              :loading="rebuilding"
              aria-label="环境操作"
              aria-haspopup="menu"
              :aria-expanded="menuOpen"
              title="环境操作"
            >
              <template #icon><MoreHorizontal :size="16" /></template> </a-button
          ></template>
          <div role="menu">
            <button
              v-if="browser?.authorized"
              type="button"
              role="menuitem"
              class="config-dropdown-item"
              :disabled="browserBusy || starting || rebuilding || diskLoading"
              @click="reauthorizeBrowser"
            >
              重新授权浏览器
            </button>
            <button
              type="button"
              role="menuitem"
              class="config-dropdown-item sandbox-rebuild"
              :disabled="!rebuildToken"
              :title="status.actions.rebuild.reason"
              @click="confirmRebuild"
            >
              重建环境
            </button>
          </div>
        </ActionDropdown>
      </div>
    </div>

    <div class="sandbox-surface">
      <div class="sandbox-overview">
        <div v-if="status?.actions.browser_viewer" class="sandbox-row">
          <span class="settings-form-label">沙盒浏览器</span>
          <a-button
            size="small"
            href="/browser"
            target="_blank"
            rel="noopener noreferrer"
            :disabled="rebuilding || !status.actions.browser_viewer.enabled"
            :title="status.actions.browser_viewer.reason"
          >
            打开浏览器
            <ExternalLink :size="14" aria-hidden="true" />
          </a-button>
        </div>
        <!-- 首次启动与第 1 代共用组件，重建后丢弃旧授权弹窗。 -->
        <SandboxBrowserSettings
          ref="browser"
          v-if="status"
          :key="status.generation || 1"
          :environment="status"
          :start-label="startLabel"
          :refresh-environment="refresh"
          :disabled="starting || rebuilding || diskLoading"
          @busy="browserBusy = $event"
          @environment-changed="refresh"
        />
        <div
          v-if="status?.actions.disk_usage"
          class="sandbox-disk"
          title="系统和主目录所在磁盘，不含共享工作区"
        >
          <div class="sandbox-row">
            <span class="settings-form-label">磁盘</span>
            <span v-if="diskUsage" class="sandbox-disk-content" title="上次手动查询的结果">
              {{ diskUsage.label }}
            </span>
            <a-button
              v-else
              class="sandbox-disk-action"
              type="link"
              :loading="diskLoading"
              :disabled="!status.actions.disk_usage.enabled || starting || browserBusy"
              :aria-label="diskActionLabel"
              :title="status.actions.disk_usage.reason || diskActionLabel"
              @click="readDiskUsage"
            >
              {{ diskActionLabel }}
            </a-button>
          </div>
          <div
            v-if="diskUsage?.percent != null"
            class="sandbox-disk-meter"
            role="meter"
            aria-label="磁盘用量"
            aria-valuemin="0"
            aria-valuemax="100"
            :aria-valuenow="diskUsage.percent"
            :aria-valuetext="diskUsage.label"
          >
            <div class="sandbox-disk-fill" :style="{ width: `${diskUsage.percent}%` }" />
          </div>
        </div>
      </div>
      <p v-if="diskError" class="settings-section-description" role="alert">{{ diskError }}</p>
      <a-alert
        v-if="error || status?.state === 'failed'"
        type="error"
        :message="error || '运行环境异常'"
        :description="
          status?.state === 'failed' && status.actions.rebuild?.enabled
            ? '可在「环境操作」菜单中重建环境。'
            : undefined
        "
        show-icon
      />
      <p v-if="status?.active_operations" class="settings-section-description">
        有 {{ status.active_operations }} 项操作正在执行或清理。
      </p>
    </div>
  </section>
</template>

<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { Modal, message } from 'ant-design-vue'
import {
  CircleAlert,
  CircleDashed,
  CircleHelp,
  CirclePlay,
  ExternalLink,
  LoaderCircle,
  Moon,
  MoreHorizontal,
  RefreshCw
} from '@lucide/vue'
import { sandboxApi } from '@/apis/sandbox_api'
import { formatSandboxDuration, sandboxTimingText } from '../model/sandboxTiming'
import { formatFileSize } from '@/shared/lib/file_utils'
import { formatFullDateTime } from '@/shared/lib/time'
import ActionDropdown from '@/shared/ui/ActionDropdown.vue'
import SandboxBrowserSettings from './SandboxBrowserSettings.vue'

const props = defineProps({ active: { type: Boolean, default: true } })
const status = ref(null)
const error = ref('')
const loading = ref(false)
const rebuilding = ref(false)
const starting = ref(false)
const browser = ref(null)
const browserBusy = ref(false)
const menuOpen = ref(false)
const diskUsage = ref(null)
const diskLoading = ref(false)
const diskError = ref('')
let diskVersion = 0
const clock = ref(Date.now())
const receivedAt = ref(clock.value)
let refreshVersion = 0
const states = {
  not_created: { label: '未创建', icon: CircleDashed, tone: 'muted' },
  running: { label: '运行中', icon: CirclePlay, tone: 'success' },
  paused: { label: '已休眠', icon: Moon, tone: 'muted' },
  creating: { label: '创建中', icon: LoaderCircle, tone: 'pending' },
  rebuilding: { label: '重建中', icon: LoaderCircle, tone: 'pending' },
  resuming: { label: '恢复中', icon: LoaderCircle, tone: 'pending' },
  pausing: { label: '休眠处理中', icon: LoaderCircle, tone: 'pending' },
  failed: { label: '环境异常', icon: CircleAlert, tone: 'error' }
}
const statePresentation = computed(
  () =>
    states[status.value?.state] ||
    (loading.value
      ? { label: '读取中', icon: LoaderCircle, tone: 'muted' }
      : { label: '状态未知', icon: CircleHelp, tone: 'muted' })
)
const sessionScoped = computed(() => status.value?.scope === 'session')
const rebuildToken = computed(() => {
  const action = status.value?.actions.rebuild
  return action?.enabled &&
    !loading.value &&
    !rebuilding.value &&
    !starting.value &&
    !browserBusy.value
    ? action.token
    : null
})
const startLabel = computed(() => {
  if (!status.value?.actions.start) return ''
  if (status.value.state === 'paused') return '唤醒 VM'
  if (status.value.state === 'running') return '确认运行状态'
  return '启动沙盒'
})
const diskActionLabel = computed(() => {
  return status.value?.state === 'paused' ? '唤醒并查询磁盘用量' : '查看磁盘用量'
})
const stateTitle = computed(() => {
  const value = status.value
  if (sessionScoped.value) return '同一会话的命令共用临时环境，空闲后自动回收'
  if (value?.state === 'paused' && value.paused_at)
    return `休眠于 ${formatFullDateTime(value.paused_at)}`
  if (value?.state === 'not_created') return '首次执行时自动创建'
  return value
    ? `空闲 ${formatSandboxDuration(value.idle_timeout_seconds)}自动休眠，执行时自动恢复`
    : ''
})
const timingText = computed(() => {
  if (sessionScoped.value) return ''
  const serverTime = Date.parse(status.value?.server_time)
  return sandboxTimingText(status.value, serverTime + clock.value - receivedAt.value)
})

function updateStatus(value) {
  if (!value.actions.disk_usage?.enabled || value.generation !== status.value?.generation) {
    clearDiskUsage()
  }
  receivedAt.value = clock.value = Date.now()
  status.value = value
  error.value = value.error || ''
}

function clearDiskUsage() {
  diskVersion++
  diskUsage.value = null
  diskLoading.value = false
  diskError.value = ''
}

async function refresh() {
  if (!props.active) return
  const version = ++refreshVersion
  loading.value = true
  error.value = ''
  try {
    const value = await sandboxApi.get()
    if (version === refreshVersion) {
      updateStatus(value)
      return value
    }
  } catch (failure) {
    if (version === refreshVersion) {
      status.value = null
      clearDiskUsage()
      error.value = failure.message || '环境状态读取失败'
    }
  } finally {
    if (version === refreshVersion) loading.value = false
  }
}

function reauthorizeBrowser() {
  menuOpen.value = false
  browser.value?.confirmAuthorization()
}

async function startSandbox() {
  if (starting.value || !status.value?.actions.start?.enabled) return
  starting.value = true
  try {
    const value = await sandboxApi.start()
    if (props.active) {
      refreshVersion++
      loading.value = false
      updateStatus(value)
    }
  } catch (failure) {
    message.error(failure.message || '启动沙盒失败，请重试')
    await refresh()
  } finally {
    starting.value = false
  }
}

async function readDiskUsage() {
  const version = ++diskVersion
  diskLoading.value = true
  diskError.value = ''
  try {
    const { used_bytes: used, available_bytes: available } = await sandboxApi.diskUsage()
    if (version !== diskVersion) return
    const capacity = used + available
    diskUsage.value = {
      label: `已用 ${formatFileSize(used)} · 可用 ${formatFileSize(available)}`,
      percent: capacity > 0 ? (used / capacity) * 100 : null
    }
  } catch (failure) {
    if (version === diskVersion) diskError.value = failure.message || '磁盘用量读取失败，请重试'
  } finally {
    if (version === diskVersion) {
      diskLoading.value = false
      await refresh()
    }
  }
}

let rebuildConfirmation

function confirmRebuild() {
  // 弹窗期间状态可能自动刷新，确认只对打开弹窗时看到的环境有效。
  const token = rebuildToken.value
  if (!token) return
  menuOpen.value = false
  rebuildConfirmation = Modal.confirm({
    title: '确认重建运行环境',
    content: '重建将清除已安装软件及用户主目录中的文件与配置。工作区文件与技能将保留。',
    okText: '确认重建',
    cancelText: '取消',
    okButtonProps: { danger: true },
    async onOk() {
      if (!props.active) return
      rebuilding.value = true
      try {
        const value = await sandboxApi.rebuild(token)
        if (props.active) {
          refreshVersion++
          loading.value = false
          updateStatus(value)
        }
        message.success('运行环境重建完成')
      } catch (failure) {
        message.error(failure.message || '环境重建失败，请刷新状态后重试')
        await refresh()
      } finally {
        rebuilding.value = false
      }
    }
  })
}

watch(
  () => props.active,
  (active, _, onCleanup) => {
    if (!active) return
    refresh()
    const clockTimer = setInterval(() => {
      clock.value = Date.now()
    }, 1000)
    const refreshTimer = setInterval(() => {
      if (!loading.value && !rebuilding.value && !starting.value && !browserBusy.value) refresh()
    }, 15000)
    onCleanup(() => {
      clearInterval(clockTimer)
      clearInterval(refreshTimer)
      menuOpen.value = false
      rebuildConfirmation?.destroy()
      rebuildConfirmation = undefined
      // 切走后丢弃在途状态，避免其触发隐藏页的浏览器查询。
      refreshVersion++
      loading.value = false
    })
  },
  { immediate: true }
)
onUnmounted(() => {
  diskVersion++
})
defineExpose({ refresh })
</script>

<style scoped>
.sandbox-settings {
  container: sandbox-overview / inline-size;
}
.sandbox-settings .sandbox-header {
  flex-direction: row;
  align-items: center;
  min-height: 32px;
  margin-bottom: 0;
}
.sandbox-header .settings-section-title {
  margin: 0;
}
.sandbox-header .settings-header-actions {
  margin-left: auto;
  justify-content: flex-end;
  flex-wrap: nowrap;
}
.sandbox-overview {
  display: grid;
  gap: 12px;
}
.sandbox-overview:not(:empty) {
  padding-top: 12px;
  margin-top: 12px;
  border-top: 1px solid var(--border-surface);
}
.sandbox-state-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 10px;
  min-width: 0;
  line-height: 22px;
}
.sandbox-state-value {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--color-text-secondary);
  font-size: 13px;
  font-weight: 500;
}
.sandbox-state-value.is-success {
  color: var(--color-success-900);
}
.sandbox-state-value.is-pending {
  color: var(--color-info-900);
}
.sandbox-state-value.is-error {
  color: var(--color-error-700);
}
.sandbox-timing,
.sandbox-scope {
  color: var(--color-text-secondary);
  font-size: 12px;
  line-height: 20px;
}
.sandbox-timing {
  flex-basis: 100%;
}
.sandbox-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.sandbox-disk-meter {
  height: 4px;
  margin-top: 4px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--gray-200);
}
.sandbox-disk-fill {
  height: 100%;
  border-radius: inherit;
  background: var(--main-color);
}
.sandbox-disk-content {
  color: var(--color-text);
  font-size: 12px;
  line-height: 20px;
}
.sandbox-disk-action {
  flex-shrink: 0;
  height: 24px;
  padding: 0;
  font-size: 12px;
}
.sandbox-icon-button {
  width: 32px;
  height: 32px;
  flex-shrink: 0;
}
.sandbox-rebuild {
  color: var(--color-error-700);
}
.sandbox-rebuild:disabled {
  color: var(--color-text-secondary);
  cursor: not-allowed;
}
.sandbox-surface > :deep(.ant-alert),
.sandbox-surface > .settings-section-description {
  margin: 12px 0 0;
}
</style>
