<script setup>
import ScheduledAgentsView from '@/modules/agents/ui/ScheduledAgents.vue'
</script>

<template>
  <div class="agent-manage-view">
    <ScheduledAgentsView title="助理" />
  </div>
</template>

<style scoped lang="less">
.agent-manage-view {
  --sidebar-page-heading-height: 44px;
  container-type: inline-size;
  display: flex;
  flex: 1;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--gray-0);
}
</style>
