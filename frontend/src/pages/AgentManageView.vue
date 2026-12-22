<script setup>
import { computed, ref } from 'vue'
import { onBeforeRouteUpdate, useRoute } from 'vue-router'
import AgentManagePanel from '@/modules/agents/ui/AgentManagePanel.vue'
import ScheduledAgentsView from '@/modules/agents/ui/ScheduledAgents.vue'

const route = useRoute()
const panel = ref(null)
const showSchedules = computed(() => route.query.tab === 'schedules')

// 标签和编辑对象共用同一路由，切换时也要让当前编辑器处理草稿。
onBeforeRouteUpdate((to) => {
  const nextSchedules = to.query.tab === 'schedules'
  if (showSchedules.value !== nextSchedules || (!nextSchedules && to.query.agent !== route.query.agent)) {
    return panel.value?.beforeLeave() ?? true
  }
})
</script>

<template>
  <div class="agent-manage-view">
    <ScheduledAgentsView v-if="showSchedules" ref="panel" />
    <AgentManagePanel v-else ref="panel" :focus-agent="String(route.query.agent || '')" />
  </div>
</template>

<style scoped lang="less">
.agent-manage-view {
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
