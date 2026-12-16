<template>
  <main class="browser-window">
    <header>
      <h1>沙盒浏览器</h1>
    </header>
    <SandboxBrowserViewer active />
  </main>
</template>

<script setup>
import SandboxBrowserViewer from '@/modules/sandbox/ui/SandboxBrowserViewer.vue'
</script>

<style scoped>
.browser-window {
  display: flex;
  flex-direction: column;
  height: 100dvh;
  min-height: 0;
  padding: 12px;
  background: var(--gray-0);
  color: var(--color-text);
}

header {
  padding: 0 16px;
}

h1 {
  margin: 0;
  font-size: 20px;
}
</style>
