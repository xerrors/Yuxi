<template>
  <section class="browser-panel" aria-label="沙盒浏览器">
    <div class="browser-content">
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
        <a-button v-if="!unsupported" type="primary" :disabled="!active" @click="connect(requiresConnection)">
          <template v-if="!requiresConnection" #icon><RefreshCw :size="16" aria-hidden="true" /></template>
          {{ requiresConnection ? '连接浏览器' : '重新连接' }}
        </a-button>
        <a-button
          v-if="staleLease"
          :loading="controlBusy === 'release'"
          @click="control('release')"
        >{{ releaseLabel }}</a-button>
      </div>
    </div>
    <p v-if="phase === 'ready' && error" class="browser-control-error browser-error" role="alert">{{ error }}</p>
    <div v-if="phase !== 'idle'" class="browser-controls">
      <div class="browser-control-bar">
        <span class="browser-status" :class="{ 'is-controlling': writable }" role="status" aria-live="polite">
          <MousePointer2 v-if="writable" :size="16" aria-hidden="true" />
          <Eye v-else :size="16" aria-hidden="true" />
          {{ statusText }}
        </span>
        <a-button
          v-if="!writable && !returning && !retryRelease && controlBusy !== 'release'"
          shape="round"
          type="primary"
          :disabled="phase !== 'ready' || Boolean(controlBusy)"
          :loading="controlBusy === 'takeover'"
          @click="control('takeover')"
        >
          操作浏览器
        </a-button>
        <a-button
          v-if="phase === 'ready' && (inputEnabled || returning || retryRelease)"
          shape="round"
          :disabled="Boolean(controlBusy)"
          :loading="controlBusy === 'release'"
          @click="control('release')"
        >{{ releaseLabel }}</a-button>
      </div>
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
import { Eye, Globe, LoaderCircle, MousePointer2, RefreshCw, Unplug } from '@lucide/vue'
import noVNC from '@novnc/novnc/lib/rfb'

// noVNC 发布 CommonJS，Vite 开发预构建与 Rollup 对 default 的解包层级不同。
const RFB = noVNC.default ?? noVNC
const props = defineProps({
  active: { type: Boolean, default: false },
  contextKey: { type: String, default: null },
  // 只决定文案；身份、接口和能否创建浏览器都由 viewerApi 表达。
  context: { type: String, required: true, validator: value => ['personal', 'takeover'].includes(value) },
  // 接口契约见 devices_api 的 BrowserViewerApi；状态通过显式 props 传入。
  viewerApi: { type: Object, default: null },
  returning: { type: Boolean, default: false }
})
const emit = defineEmits(['lost'])
const api = computed(() => props.viewerApi)
const canProvision = computed(() => typeof props.viewerApi?.startCubeBrowser === 'function')
const screen = ref(null)
const phase = ref('idle')
const inputEnabled = ref(false)
const error = ref('')
const controlBusy = ref('')
const retryRelease = ref(false)
const provisioning = ref(false)
const requiresConnection = ref(false)
const takeoverChosen = ref(false)
const staleLease = ref(null)
const unsupported = typeof WebSocket === 'undefined'
const writable = ref(false)
const releaseLabel = computed(() => (props.context === 'takeover' ? '交还给智能体' : '停止操作'))
const idleTitle = computed(() => {
  if (unsupported) return '浏览器画面不可用'
  return requiresConnection.value ? '浏览器未就绪' : '观看已断开'
})
const statusText = computed(() => {
  if (phase.value === 'connecting') return '仅观看'
  if (controlBusy.value === 'release') return props.context === 'takeover' ? '正在交还浏览器，仅观看' : '正在停止操作'
  if (props.returning) return '等待确认交还，仅观看'
  if (controlBusy.value === 'takeover') return '正在准备操作'
  return writable.value ? '正在操作浏览器' : '仅观看'
})
let generation = 0
let transport = null
let rfb = null
let lease = null
let pollTimer = null
let idleTimer = null
let idleReleasePending = false
let provisionDeadline = null
let requestAbort = null
const IDLE_RELEASE_MS = 90000
const INPUT_EVENTS = ['pointermove', 'pointerdown', 'keydown', 'wheel']

/** 有人操作时重新计时，长时间无操作就自动交还人工输入门。 */
function armIdleRelease() {
  clearTimeout(idleTimer)
  idleReleasePending = false
  if (!writable.value) return
  idleTimer = setTimeout(() => {
    // 控制请求进行中时交给它的收尾处理，不能丢掉自动交还。
    if (controlBusy.value) idleReleasePending = true
    else void control('release')
  }, IDLE_RELEASE_MS)
}

function markInput() {
  if (writable.value) armIdleRelease()
}

/** 立即撤销本地输入，失效所有旧回调；不发送 release。 */
function disconnect() {
  generation += 1
  clearTimeout(pollTimer)
  clearTimeout(idleTimer)
  idleReleasePending = false
  clearTimeout(provisionDeadline)
  requestAbort?.abort()
  requestAbort = null
  takeoverChosen.value = false
  writable.value = false
  if (rfb) {
    rfb.viewOnly = true
    rfb.focusOnClick = false
    rfb.disconnect()
    rfb = null
  }
  transport?.disconnect()
  transport = null
  lease = null
  phase.value = 'idle'
  inputEnabled.value = false
  controlBusy.value = ''
  retryRelease.value = false
  provisioning.value = false
  requiresConnection.value = false
  error.value = ''
}

/** 初次打开仅观看，只有明确按钮操作才创建或唤醒浏览器。 */
async function connect(provision = false) {
  if (!props.active || unsupported) return
  disconnect()
  const currentGeneration = generation
  const current = () => generation === currentGeneration && props.active
  const fail = (message, needsConnection = false) => {
    if (!current()) return
    if (lease) staleLease.value = lease
    disconnect()
    requiresConnection.value = needsConnection
    error.value = message
    emit('lost')
  }
  phase.value = 'connecting'
  provisioning.value = provision
  requestAbort = new AbortController()
  const signal = requestAbort.signal
  try {
    if (!api.value) throw new Error('浏览器观看接口未就绪')
    if (provision && canProvision.value) {
      // 总期限包含 POST、轮询间隔和 GET，不随 connecting 响应重新计时。
      provisionDeadline = setTimeout(() => fail('连接浏览器超时，请重试', true), 60000)
      const result = await api.value.startCubeBrowser({ signal })
      if (result?.status !== 'ready') throw new Error('浏览器尚未就绪，请重试')
    }
    if (!current()) return
    clearTimeout(provisionDeadline)
    provisioning.value = false
    transport = api.value.openViewer({
      onReady(socket, ready) {
        if (!current()) return
        lease = ready
        staleLease.value = null
        inputEnabled.value = ready.inputEnabled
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
          phase.value = 'ready'
          schedulePoll()
        })
        rfb.addEventListener('disconnect', () => fail('浏览器画面已断开，请重新连接'))
        rfb.addEventListener('securityfailure', () => fail('浏览器画面认证失败，请重新连接'))
        rfb.addEventListener('credentialsrequired', () => fail('当前浏览器画面认证方式不受支持'))
      },
      onError: (cause) => fail(
        cause.code === 'sandbox_busy' ? '环境正在操作，请稍后重试' : cause.message,
        canProvision.value && cause.code === 'browser_view_not_ready'
      ),
      onClose: () => fail('浏览器观看已断开，请重新连接')
    })
  } catch (cause) {
    fail(cause.message || '连接浏览器失败，请重试', provisioning.value)
  }
}

/** 状态轮询与控制操作共用串行入口；交还也接受断开前的最后租约。 */
async function control(action) {
  const target = lease ?? staleLease.value
  if (!props.active || controlBusy.value || !target) return
  if (action !== 'release' && phase.value !== 'ready') return
  if (action === 'takeover' && props.returning) return
  const currentGeneration = generation
  const currentRfb = rfb
  controlBusy.value = action
  clearTimeout(pollTimer)
  error.value = ''
  if (action === 'release') retryRelease.value = true
  if (action !== 'status') {
    takeoverChosen.value = action === 'takeover'
    writable.value = false
    if (currentRfb) {
      currentRfb.viewOnly = true
      currentRfb.focusOnClick = false
    }
  }
  try {
    const result = await api.value.controlViewer({
      instance_id: target.instance_id, connection_id: target.connection_id, action
    }, { signal: action === 'release' ? undefined : requestAbort?.signal })
    if (generation !== currentGeneration) return
    inputEnabled.value = result.inputEnabled
    if (!result.inputEnabled) {
      takeoverChosen.value = false
      retryRelease.value = false
    }
    if (!currentRfb) {
      // 连接已断开：交还成功即收口，没有画面可以恢复输入。
      staleLease.value = null
      return
    }
    const wasWritable = !currentRfb.viewOnly
    writable.value = result.inputEnabled && takeoverChosen.value && !props.returning
    currentRfb.viewOnly = !writable.value
    currentRfb.focusOnClick = writable.value
    if (writable.value && !wasWritable) {
      currentRfb.focus()
      armIdleRelease()
    } else if (!writable.value) {
      clearTimeout(idleTimer)
    }
  } catch (cause) {
    if (generation !== currentGeneration) return
    // 接管失败或状态未知时保持只读，后续 status 成功也不能偷偷恢复输入。
    takeoverChosen.value = false
    writable.value = false
    clearTimeout(idleTimer)
    if (currentRfb) {
      currentRfb.viewOnly = true
      currentRfb.focusOnClick = false
    }
    error.value = cause.message || '浏览器控制失败，请重试'
  } finally {
    if (generation === currentGeneration) {
      controlBusy.value = ''
      if (idleReleasePending && writable.value) {
        idleReleasePending = false
        void control('release')
      } else {
        schedulePoll()
      }
    }
  }
}

/** 只在可见、画面已连接且没有控制请求时安排下一次查询；等待交接时更密。 */
function schedulePoll() {
  clearTimeout(pollTimer)
  if (props.active && phase.value === 'ready') {
    pollTimer = setTimeout(() => void control('status'), 5000)
  }
}

watch([
  () => props.active, () => props.contextKey, () => props.viewerApi,
  () => props.viewerApi?.identityKey?.() ?? ''
], disconnect, { flush: 'sync' })
onMounted(() => {
  for (const type of INPUT_EVENTS) screen.value?.addEventListener?.(type, markInput, { passive: true })
  if (props.active) void connect()
})
onDeactivated(disconnect)
onBeforeUnmount(() => {
  for (const type of INPUT_EVENTS) screen.value?.removeEventListener?.(type, markInput)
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
  &.is-controlling { color: var(--color-text); }
  svg { flex-shrink: 0; }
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
  aspect-ratio: 16 / 10;
  min-height: 160px;
  overflow: hidden;
  border: 1px solid var(--border-surface);
  border-radius: 8px;
  background: var(--gray-25);
}
.browser-screen {
  position: absolute;
  inset: 0;
  &.is-hidden { visibility: hidden; }
  :deep(canvas:focus-visible) { outline: 2px solid var(--main-color); outline-offset: -2px; }
}
.browser-placeholder {
  position: absolute;
  inset: 0;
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
  p { margin: 0; }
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
  to { transform: rotate(360deg); }
}
@media (prefers-reduced-motion: reduce) {
  .browser-spinner { animation: none; }
}
</style>
