<template>
  <section ref="panel" class="browser-panel" aria-label="沙盒浏览器">
    <div class="browser-content" :style="{ '--screen-ratio': screenRatio }">
      <div
        ref="screen"
        class="browser-screen"
        :class="{ 'is-hidden': phase !== 'ready' }"
        :aria-hidden="phase !== 'ready'"
      />
      <div v-if="phase === 'connecting'" class="browser-placeholder" role="status">
        <LoaderCircle class="browser-spinner" :size="28" aria-hidden="true" />
        <p>{{ provisioning ? '正在连接浏览器…' : '正在连接观看画面…' }}</p>
      </div>
      <div v-else-if="phase === 'idle'" class="browser-placeholder">
        <Globe :size="28" aria-hidden="true" />
        <p class="browser-placeholder-title">{{ idleTitle }}</p>
        <p v-if="unsupported">请使用支持 WebSocket 的浏览器。</p>
        <p v-else-if="error" class="browser-error" role="alert">{{ error }}</p>
        <a-button
          v-if="!unsupported && !requiresCube"
          type="primary"
          :disabled="!active"
          @click="connect(requiresConnection)"
        >
          <template v-if="!requiresConnection" #icon>
            <RefreshCw :size="16" aria-hidden="true" />
          </template>
          {{ requiresConnection ? '连接浏览器' : '重新连接' }}
        </a-button>
      </div>
    </div>
    <p v-if="phase === 'ready' && error" class="browser-control-error browser-error" role="alert">
      {{ error }}
    </p>
    <div v-if="phase !== 'idle'" class="browser-controls">
      <div class="browser-control-bar">
        <span
          class="browser-status"
          :class="{ 'is-controlling': writable }"
          role="status"
          aria-live="polite"
        >
          <MousePointer2 v-if="writable" :size="16" aria-hidden="true" />
          <Eye v-else :size="16" aria-hidden="true" />
          {{ statusText }}
        </span>
        <a-button
          v-if="!writable && controlBusy !== 'release'"
          shape="round"
          type="primary"
          :disabled="phase !== 'ready' || Boolean(controlBusy)"
          :loading="controlBusy === 'takeover'"
          @click="control(true)"
        >
          操作浏览器
        </a-button>
        <a-button
          v-else
          shape="round"
          :disabled="Boolean(controlBusy)"
          :loading="controlBusy === 'release'"
          @click="control(false)"
        >
          停止操作
        </a-button>
      </div>
      <a-button
        v-if="canFullscreen"
        type="text"
        shape="circle"
        :title="fullscreen ? '退出全屏' : '全屏'"
        :aria-label="fullscreen ? '退出全屏' : '全屏'"
        @click="toggleFullscreen"
      >
        <template #icon>
          <Minimize v-if="fullscreen" :size="16" aria-hidden="true" />
          <Maximize v-else :size="16" aria-hidden="true" />
        </template>
      </a-button>
      <a-button
        type="text"
        shape="circle"
        title="断开观看"
        aria-label="断开观看"
        @click="disconnect"
      >
        <template #icon><Unplug :size="16" aria-hidden="true" /></template>
      </a-button>
    </div>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, onDeactivated, onMounted, ref, watch } from 'vue'
import {
  Eye,
  Globe,
  LoaderCircle,
  Maximize,
  Minimize,
  MousePointer2,
  RefreshCw,
  Unplug
} from '@lucide/vue'
import RFB from '@novnc/novnc'
import { getApiToken } from '@/apis/auth_context'
import { sandboxBrowserApi } from '@/apis/sandbox_browser_api'

const props = defineProps({ active: Boolean })
const panel = ref(null)
const canFullscreen = typeof document !== 'undefined' && document.fullscreenEnabled
const fullscreen = ref(false)
const screen = ref(null)
// 连接前采用 Cube 默认分辨率，握手完成后按实际画面调整外框。
const screenRatio = ref(1360 / 900)
const phase = ref('idle')
const error = ref('')
const controlBusy = ref('')
const provisioning = ref(false)
const requiresConnection = ref(false)
const requiresCube = ref(false)
const unsupported = typeof WebSocket === 'undefined'
const writable = ref(false)
const idleTitle = computed(() => {
  if (unsupported || requiresCube.value) return '浏览器画面不可用'
  return requiresConnection.value ? '浏览器未就绪' : '观看已断开'
})
const statusText = computed(() => {
  if (controlBusy.value === 'release') return '正在停止操作'
  if (controlBusy.value === 'takeover') return '正在准备操作'
  return writable.value ? '正在操作浏览器' : '仅观看'
})
let generation = 0
let transport = null
let rfb = null
let connectionId = null
let idleTimer = null
let connectDeadline = null
let requestAbort = null
const IDLE_RELEASE_MS = 90000
const INPUT_EVENTS = ['pointermove', 'pointerdown', 'keydown', 'wheel']

function syncFullscreen() {
  fullscreen.value = document.fullscreenElement === panel.value
}

async function toggleFullscreen() {
  try {
    if (fullscreen.value) await document.exitFullscreen()
    else await panel.value.requestFullscreen()
  } catch {
    error.value = '无法切换全屏，请重试'
  }
}

/** 操作屏幕时重置计时，空闲后主动恢复仅观看。 */
function armIdleRelease() {
  if (!writable.value) return
  clearTimeout(idleTimer)
  idleTimer = setTimeout(() => void control(false), IDLE_RELEASE_MS)
}

/** 先关闭本地输入并使旧回调失效，断流后由沙盒释放已按下的键鼠。 */
function disconnect() {
  generation += 1
  clearTimeout(idleTimer)
  clearTimeout(connectDeadline)
  requestAbort?.abort()
  requestAbort = null
  writable.value = false
  if (rfb) {
    rfb.viewOnly = true
    rfb.focusOnClick = false
    rfb.disconnect()
    rfb = null
  }
  transport?.disconnect()
  transport = null
  connectionId = null
  phase.value = 'idle'
  controlBusy.value = ''
  provisioning.value = false
  requiresConnection.value = false
  requiresCube.value = false
  error.value = ''
  if (fullscreen.value) void document.exitFullscreen().catch(() => {})
}

/** 初次打开仅观看，只有明确按钮操作才创建或唤醒浏览器。 */
async function connect(provision = false) {
  if (!props.active || unsupported) return
  disconnect()
  const currentGeneration = generation
  const current = () => generation === currentGeneration && props.active
  const fail = (message, needsConnection = false, code = '') => {
    if (!current()) return
    disconnect()
    requiresCube.value = code === 'browser_view_requires_cube'
    requiresConnection.value = needsConnection
    error.value = message
  }
  phase.value = 'connecting'
  provisioning.value = provision
  requestAbort = new AbortController()
  const signal = requestAbort.signal
  try {
    if (provision) {
      // 首次连接可能还需要创建沙盒。
      connectDeadline = setTimeout(() => fail('连接浏览器超时，请重试', true), 260000)
      const result = await sandboxBrowserApi.start({ signal })
      if (result?.status !== 'ready') throw new Error('浏览器尚未就绪，请重试')
    }
    if (!current()) return
    clearTimeout(connectDeadline)
    provisioning.value = false
    transport = sandboxBrowserApi.openViewer({
      onReady(socket, id) {
        if (!current()) return
        connectionId = id
        // 网关确认连接后，仍需等待 RFB 协议握手完成。
        connectDeadline = setTimeout(() => fail('浏览器画面连接超时，请重新连接'), 35000)
        // noVNC 在握手回调内同步接管 socket，不能在此 await 丢失首个 RFB 帧。
        rfb = new RFB(screen.value, socket)
        rfb.viewOnly = true
        rfb.focusOnClick = false
        rfb.scaleViewport = true
        rfb.resizeSession = false
        rfb.clipViewport = false
        rfb.background = 'var(--gray-25)'
        rfb.addEventListener('connect', () => {
          if (!current()) return
          clearTimeout(connectDeadline)
          const canvas = screen.value.querySelector('canvas')
          if (canvas?.width && canvas.height) screenRatio.value = canvas.width / canvas.height
          phase.value = 'ready'
        })
        rfb.addEventListener('disconnect', () => fail('浏览器画面已断开，请重新连接'))
        rfb.addEventListener('securityfailure', () => fail('浏览器画面认证失败，请重新连接'))
        rfb.addEventListener('credentialsrequired', () => fail('当前浏览器画面认证方式不受支持'))
      },
      onError: (cause) => {
        if (cause.code === 'browser_view_not_ready') fail('', true)
        else fail(cause.message, false, cause.code)
      }
    })
  } catch (cause) {
    fail(cause.message || '连接浏览器失败，请重试', provisioning.value)
  }
}

/**
 * 获得服务端许可后才启用输入，停止时立即只读。
 * 若请求结果未知，关闭整条连接以免远端仍允许输入。
 */
async function control(enabled) {
  if (!props.active || controlBusy.value || phase.value !== 'ready') return
  const currentGeneration = generation
  controlBusy.value = enabled ? 'takeover' : 'release'
  error.value = ''
  clearTimeout(idleTimer)
  writable.value = false
  rfb.viewOnly = true
  rfb.focusOnClick = false
  const deadline = setTimeout(() => {
    if (generation !== currentGeneration) return
    disconnect()
    error.value = '浏览器控制超时，请重新连接'
  }, 35000)
  try {
    await sandboxBrowserApi.setInput(connectionId, enabled, { signal: requestAbort.signal })
    if (generation !== currentGeneration) return
    writable.value = enabled
    rfb.viewOnly = !enabled
    rfb.focusOnClick = enabled
    if (enabled) {
      rfb.focus()
      armIdleRelease()
    }
  } catch (cause) {
    if (generation !== currentGeneration) return
    disconnect()
    error.value = cause.message || '浏览器控制失败，请重新连接'
  } finally {
    clearTimeout(deadline)
    if (generation === currentGeneration) controlBusy.value = ''
  }
}

watch([() => props.active, getApiToken], disconnect, { flush: 'sync' })
onMounted(() => {
  if (canFullscreen) document.addEventListener('fullscreenchange', syncFullscreen)
  for (const type of INPUT_EVENTS)
    screen.value.addEventListener(type, armIdleRelease, { passive: true, capture: true })
  if (props.active) void connect()
})
onDeactivated(disconnect)
onBeforeUnmount(() => {
  if (canFullscreen) document.removeEventListener('fullscreenchange', syncFullscreen)
  for (const type of INPUT_EVENTS) screen.value.removeEventListener(type, armIdleRelease, true)
  disconnect()
})
</script>

<style scoped lang="less">
.browser-panel {
  display: flex;
  flex: 1;
  flex-direction: column;
  justify-content: safe center;
  gap: 12px;
  min-height: 0;
  min-width: 0;
  padding: 12px;
  overflow: auto;
  color: var(--color-text);
  background: var(--gray-0);
}
.browser-controls,
.browser-control-bar {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: 8px;
}
.browser-control-bar {
  padding: 4px;
  border: 1px solid var(--border-surface);
  border-radius: 24px;
  background: var(--gray-25);
}
.browser-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  color: var(--color-text-secondary);
  font-size: 12px;
  font-weight: 500;
  &.is-controlling {
    color: var(--color-text);
  }
  svg {
    flex-shrink: 0;
  }
}
.browser-error {
  color: var(--color-error-700);
  overflow-wrap: anywhere;
}
.browser-control-error {
  margin: 0 auto;
  padding: 8px 12px;
  border-radius: 8px;
  background: var(--color-error-50);
  text-align: center;
  font-size: 13px;
}
.browser-content {
  position: relative;
  container-type: size;
  width: 100%;
  aspect-ratio: var(--screen-ratio);
  min-height: 0;
}
.browser-screen,
.browser-placeholder {
  position: absolute;
  inset: 0;
  margin: auto;
  width: min(100%, calc(100cqh * var(--screen-ratio)));
  border-radius: 8px;
  box-shadow: 0 0 0 1px var(--border-surface);
  background: var(--gray-25);
  overflow: hidden;
}
.browser-screen {
  &.is-hidden {
    visibility: hidden;
  }
  :deep(canvas:focus-visible) {
    outline: 2px solid var(--main-color);
    outline-offset: -2px;
  }
}
.browser-placeholder {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: safe center;
  gap: 12px;
  overflow: auto;
  padding: 20px;
  color: var(--color-text-secondary);
  text-align: center;
  font-size: 13px;
  p {
    margin: 0;
  }
}
.browser-placeholder-title {
  color: var(--color-text);
  font-weight: 500;
}

.browser-spinner {
  color: var(--main-color);
  animation: browser-spin 1s linear infinite;
}
@keyframes browser-spin {
  to {
    transform: rotate(360deg);
  }
}
@media (prefers-reduced-motion: reduce) {
  .browser-spinner {
    animation: none;
  }
}
</style>
