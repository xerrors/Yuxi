<template>
  <section class="takeover-panel" aria-label="操作浏览器">
    <template v-if="state.viewer">
      <p v-if="state.error" class="takeover-error" role="alert">{{ state.error }}</p>
      <a-button v-if="state.phase === 'returning'" :loading="state.busy" @click="session.recover">
        重试交还
      </a-button>
      <BrowserPanel
        :key="state.key"
        :context-key="state.key"
        context="takeover"
        :viewer-api="state.viewer"
        :returning="state.phase === 'returning'"
        :active="active"
        @lost="session.recover"
      />
    </template>
    <div v-else class="takeover-card">
      <p v-if="state.phase === 'finished'" role="status">已交还浏览器，回到对话回复即可继续。</p>
      <p v-else-if="state.error" class="takeover-error" role="alert">{{ state.error }}</p>
      <p v-else-if="state.phase === 'returning'" role="status">正在确认交还结果…</p>
      <p v-else-if="!ticket">请从发起任务的应用确认身份并打开接管链接。</p>
      <p v-else>{{ reason || '需要你在浏览器中完成操作。' }}打开画面后点击「操作浏览器」，完成后交还给智能体。</p>
      <a-button v-if="state.phase === 'returning'" type="primary" :loading="state.busy" @click="session.recover">
        重试交还
      </a-button>
      <a-button
        v-else-if="ticket && ['idle', 'pending'].includes(state.phase)"
        type="primary"
        :loading="state.busy"
        @click="redeem"
      >
        操作浏览器
      </a-button>
    </div>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, watch } from 'vue'
import { createBrowserTakeoverSession } from '@/modules/session'
import BrowserPanel from './BrowserPanel.vue'

const props = defineProps({
  turnId: { type: String, required: true },
  waitpointId: { type: String, required: true },
  ticket: { type: String, default: '' },
  reason: { type: String, default: '' },
  active: { type: Boolean, default: false }
})
const emit = defineEmits(['redeemed'])
const session = createBrowserTakeoverSession()
const { state } = session
const targetKey = computed(() => `${props.turnId}:${props.waitpointId}`)

/** 兑换成功后由宿主清理链接里的票据，失败原因保留在面板内。 */
async function redeem() {
  if (await session.redeem(props.ticket)) emit('redeemed')
}

watch(targetKey, () => session.select(props), { immediate: true, flush: 'sync' })
onBeforeUnmount(session.dispose)
</script>

<style scoped lang="less">
.takeover-panel {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 12px;
  min-height: 0;
  min-width: 0;
  padding: 12px;
  overflow: auto;
  color: var(--color-text);
  background: var(--gray-0);
}

.takeover-card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 12px;

  p {
    margin: 0;
    color: var(--color-text-secondary);
    font-size: 13px;
  }
}

.takeover-error {
  color: var(--color-error-700);
  overflow-wrap: anywhere;
}
</style>
