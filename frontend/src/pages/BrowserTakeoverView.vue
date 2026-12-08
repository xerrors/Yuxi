<template>
  <main class="takeover-page">
    <section v-if="viewer" class="takeover-window">
      <h1>接管浏览器</h1>
      <BrowserPanel :key="targetKey" :thread-id="targetKey" :viewer-api="viewer" active />
    </section>
    <section v-else class="takeover-card" aria-labelledby="takeover-heading">
      <h1 id="takeover-heading" ref="heading" tabindex="-1">{{ finished ? '已交还浏览器' : '接管浏览器' }}</h1>
      <p v-if="finished" role="status">智能体将继续执行原任务。可以返回发起任务的应用。</p>
      <p v-else-if="error" class="takeover-error" role="alert">{{ error }}</p>
      <p v-else-if="!ticket">请从发起任务的应用确认身份并打开接管链接。</p>
      <p v-else>打开浏览器画面后，点击「取得控制权」开始操作。</p>
      <a-button v-if="retryCompletion && !finished" type="primary" :loading="busy" @click="retryCompletion">
        重试交还
      </a-button>
      <a-button v-else-if="ticket && !finished" type="primary" :loading="busy" @click="redeem">
        打开浏览器
      </a-button>
    </section>
  </main>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { createBrowserTakeoverApi } from '@/apis/devices_api'
import BrowserPanel from '@/modules/session/ui/BrowserPanel.vue'

const route = useRoute()
const router = useRouter()
const heading = ref(null)
const viewer = shallowRef(null)
const error = ref('')
const busy = ref(false)
const finished = ref(false)
const retryCompletion = shallowRef(null)
const targetKey = computed(() => `browser-takeover:${route.params.turnId}:${route.params.waitpointId}`)
const ticket = computed(() => {
  const value = new URLSearchParams(route.hash.slice(1)).get('ticket')
  return /^[a-f0-9]{64}$/.test(value ?? '') ? value : ''
})
let request = null

/** 同标签页刷新可恢复观看。凭据只用于这次接管。 */
function createViewer(storageKey, token) {
  const { turnId, waitpointId } = route.params
  const api = createBrowserTakeoverApi(turnId, waitpointId, () => token, {
    onReturning: () => sessionStorage.setItem(storageKey, `returning:${token}`),
    isReturning: () => sessionStorage.getItem(storageKey) === `returning:${token}`,
    onReturned: () => {
      sessionStorage.removeItem(storageKey)
      if (targetKey.value !== storageKey) return
      viewer.value = null
      finished.value = true
      void nextTick(() => heading.value?.focus())
    }
  })
  return api
}

/** 只有用户显式点击才兑换，网络重试沿用同一个浏览器证明。 */
async function redeem() {
  if (busy.value || !ticket.value) return
  const key = targetKey.value
  const stored = sessionStorage.getItem(key)
  const token = stored?.startsWith('pending:')
    ? stored.slice('pending:'.length)
    : Array.from(crypto.getRandomValues(new Uint8Array(32)), (byte) => byte.toString(16).padStart(2, '0')).join('')
  sessionStorage.setItem(key, `pending:${token}`)
  const api = createViewer(key, token)
  const controller = new AbortController()
  request = controller
  busy.value = true
  error.value = ''
  try {
    await api.redeem(ticket.value, { signal: controller.signal })
    if (request !== controller) return
    sessionStorage.setItem(key, `ready:${token}`)
    viewer.value = api
    await router.replace({ hash: '' })
  } catch (cause) {
    if (request === controller) {
      error.value = cause.response?.data?.detail?.code === 'browser_takeover_expired'
        ? '接管链接已过期，请返回发起任务的应用。'
        : cause.message
    }
  } finally {
    if (request === controller) {
      request = null
      busy.value = false
    }
  }
}

watch(targetKey, (key) => {
  request?.abort()
  request = null
  busy.value = false
  finished.value = false
  retryCompletion.value = null
  error.value = ''
  viewer.value = null
  const stored = sessionStorage.getItem(key)
  if (stored?.startsWith('ready:')) {
    viewer.value = createViewer(key, stored.slice('ready:'.length))
  } else if (stored?.startsWith('returning:')) {
    const api = createViewer(key, stored.slice('returning:'.length))
    const recover = async () => {
      busy.value = true
      error.value = ''
      try {
        await api.complete()
      } catch (cause) {
        if (targetKey.value !== key) return
        if (cause.response?.data?.detail?.code === 'browser_takeover_not_returned') {
          retryCompletion.value = null
          viewer.value = api
        } else {
          error.value = cause.message
          retryCompletion.value = recover
        }
      } finally {
        if (targetKey.value === key) busy.value = false
      }
    }
    void recover()
  }
}, { immediate: true })

onBeforeUnmount(() => { request?.abort() })
</script>

<style scoped>
.takeover-page {
  display: grid;
  min-height: 100dvh;
  padding: 24px;
  background: var(--gray-25);
  color: var(--gray-900);
  place-items: center;
}

.takeover-card,
.takeover-window {
  min-width: 0;
  padding: 24px;
  border: 1px solid var(--gray-200);
  border-radius: 16px;
  background: var(--gray-0);
}

.takeover-card {
  width: min(100%, 440px);
}

.takeover-window {
  display: grid;
  width: min(100%, 1440px);
  height: calc(100dvh - 48px);
  grid-template-rows: auto minmax(0, 1fr);
}

.takeover-card h1,
.takeover-window h1 {
  margin: 0 0 12px;
  font-size: 20px;
}

.takeover-card p {
  margin: 0 0 16px;
  color: var(--gray-700);
}

.takeover-card .takeover-error {
  color: var(--color-error-700);
}
</style>
