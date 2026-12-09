<template>
  <main class="takeover-page">
    <section class="takeover-window">
      <header>
        <h1>操作浏览器</h1>
      </header>
      <BrowserTakeoverPanel
        :turn-id="String(route.params.turnId)"
        :waitpoint-id="String(route.params.waitpointId)"
        :ticket="ticket"
        active
        @redeemed="clearTicket"
      />
    </section>
  </main>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BrowserTakeoverPanel from '@/modules/session/ui/BrowserTakeoverPanel.vue'

const route = useRoute()
const router = useRouter()
const ticket = computed(() => {
  const value = new URLSearchParams(route.hash.slice(1)).get('ticket')
  return /^[a-f0-9]{64}$/.test(value ?? '') ? value : ''
})

/** 兑换后清掉地址栏票据，避免刷新时重复兑换同一链接。 */
function clearTicket() {
  if (!ticket.value) return
  void router.replace({ hash: '' })
}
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

.takeover-window {
  display: grid;
  width: min(100%, 1440px);
  height: calc(100dvh - 48px);
  min-width: 0;
  padding: 24px;
  border: 1px solid var(--gray-200);
  border-radius: 16px;
  background: var(--gray-0);
  grid-template-rows: auto minmax(0, 1fr);
}

.takeover-window h1 {
  margin: 0 0 12px;
  font-size: 20px;
}
</style>
