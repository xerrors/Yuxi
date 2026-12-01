<script setup>
import { computed, ref } from 'vue'
import { Bot, CalendarClock } from '@lucide/vue'
import { onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'

import PageSidebar from '@/shared/ui/PageSidebar.vue'
import SidebarPageLayout from '@/shared/ui/SidebarPageLayout.vue'
import AgentManagePanel from '@/modules/agents/ui/AgentManagePanel.vue'
import ScheduledAgentsView from '@/modules/agents/ui/ScheduledAgents.vue'

const route = useRoute()
const router = useRouter()

const schedulePanelRef = ref(null)
const agentPanelRef = ref(null)

const views = {
  agents: { label: '智能体', icon: Bot },
  schedules: { label: '定时任务', icon: CalendarClock }
}
const normalizeTab = (tab) => tab === 'schedules' ? 'schedules' : 'agents'
const activeTab = computed(() => normalizeTab(route.query.tab))

/** 在视图或直达对象变化前处理当前编辑草稿。 */
onBeforeRouteUpdate((to) => {
  const nextTab = normalizeTab(to.query.tab)
  if (activeTab.value === 'schedules') {
    return nextTab === 'schedules' || (schedulePanelRef.value?.beforeLeave?.() ?? true)
  }
  if (nextTab !== 'agents' || to.query.agent !== route.query.agent) {
    return agentPanelRef.value?.beforeLeave?.() ?? true
  }
  return true
})

/** 保留当前查询参数，由路由守卫决定是否接受切换。 */
async function requestTabChange(nextTab) {
  if (nextTab === activeTab.value) return
  await router.replace({ query: { ...route.query, tab: nextTab } })
}
</script>

<template>
  <SidebarPageLayout>
    <template #sidebar>
      <PageSidebar title="智能体管理" nav-label="智能体管理视图切换">
        <button
          v-for="(view, key) in views"
          :key="key"
          class="page-sidebar-item"
          type="button"
          :aria-current="activeTab === key ? 'page' : null"
          @click="requestTabChange(key)"
        >
          <component :is="view.icon" :size="16" aria-hidden="true" />
          {{ view.label }}
        </button>
      </PageSidebar>
    </template>

    <AgentManagePanel
      v-show="activeTab === 'agents'"
      ref="agentPanelRef"
      :focus-agent="activeTab === 'agents' ? String(route.query.agent || '') : ''"
    />
    <ScheduledAgentsView v-if="activeTab === 'schedules'" ref="schedulePanelRef" />
  </SidebarPageLayout>
</template>
