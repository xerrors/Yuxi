<template>
  <main class="browser-window">
    <header>
      <h1>浏览器</h1>
      <p>完成操作后返回原对话继续。</p>
    </header>
    <BrowserPanel
      context="personal"
      context-key="personal-browser-window"
      :viewer-api="personalBrowserApi"
      active
    />
  </main>
</template>

<script setup>
import { personalBrowserApi } from '@/apis/devices_api'
import BrowserPanel from '@/modules/session/ui/BrowserPanel.vue'
</script>

<style scoped>
.browser-window {
  display: flex;
  flex-direction: column;
  height: 100dvh;
  min-height: 0;
  padding: 20px;
  background: var(--gray-0);
  color: var(--color-text);
}

header {
  padding: 0 16px;
}

h1 {
  margin: 0 0 4px;
  font-size: 20px;
}

p {
  margin: 0;
  color: var(--color-text-secondary);
  font-size: 14px;
}
</style>
