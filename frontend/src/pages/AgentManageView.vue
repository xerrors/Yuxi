<script setup>
import { inject, ref } from 'vue'

import Assistant from '@/modules/agents/ui/Assistant.vue'

const { enabled, discoveryFailed, retryDiscovery } = inject('assistantNavigation', {
  enabled: ref(false), discoveryFailed: ref(false)
})
</script>

<template>
  <div class="assistant-page">
    <div class="assistant-page-content">
      <div v-if="enabled === null" class="discovery-status">
        <template v-if="discoveryFailed">
          <p role="alert">无法读取助理启用状态。</p>
          <a-button @click="retryDiscovery">重新检查</a-button>
        </template>
        <p v-else role="status">正在检查助理是否已启用…</p>
      </div>
      <div v-else-if="enabled === false" class="discovery-status" role="status">
        当前部署未启用助理。
      </div>
      <Assistant v-if="enabled === true" />
    </div>
  </div>
</template>

<style scoped>
.assistant-page {
  position: relative;
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--gray-0);
}

.assistant-page-content {
  flex: 1;
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

.discovery-status { margin: auto; padding: 24px; text-align: center; color: var(--color-text-secondary); }
.discovery-status p { margin: 0; }
.discovery-status button { margin-top: 12px; }
</style>
