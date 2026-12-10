<script setup>
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import PageHeader from '@/shared/ui/PageHeader.vue'
import ModelProviderManagePanel from '@/modules/settings/ui/ModelProviderManagePanel.vue'
import ApiIntegrationPanel from '@/modules/settings/ui/ApiIntegrationPanel.vue'
import { useUserStore } from '@/modules/identity'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'

const AgentFeedbackList = createAsyncPanel(
  () => import('@/modules/dashboard/ui/AgentFeedbackList.vue')
)
const DashboardView = createAsyncPanel(() => import('./DashboardView.vue'))
const UserManagementComponent = createAsyncPanel(
  () => import('@/modules/settings/ui/UserManagementComponent.vue')
)
const route = useRoute()
const router = useRouter()
const userStore = useUserStore()

const dashboardRef = ref(null)
const providerPanelRef = ref(null)
const apiIntegrationPanelRef = ref(null)

const tabs = computed(() => {
  const tabs = []
  if (userStore.isAdmin) {
    tabs.push({ key: 'providers', label: '模型供应商' }, { key: 'users', label: '用户管理' })
  }
  if (userStore.isSuperAdmin) {
    tabs.push(
      { key: 'overview', label: '系统概览' },
      { key: 'feedback', label: '智能体反馈' },
      { key: 'integration', label: 'API 集成' }
    )
  }
  return tabs
})

const activeTab = computed(() => {
  const tab = route.query.tab
  const visibleTab = tabs.value.find((item) => item.key === tab)
  if (visibleTab) return visibleTab.key
  // 部门管理已并入用户管理，旧书签仍落到用户管理。
  if (tab === 'departments' && userStore.isAdmin) return 'users'
  return tabs.value[0]?.key
})

const loading = computed(() => providerPanelRef.value?.loading || apiIntegrationPanelRef.value?.loading || dashboardRef.value?.loading || false)

/** 将当前管理标签写入链接。 */
function requestTabChange({ key }) {
  if (key === activeTab.value) return
  return router.replace({ query: { ...route.query, tab: key }, hash: route.hash })
}
</script>

<template>
  <div class="system-manage-view">
    <PageHeader
      :active-key="activeTab"
      title="系统管理"
      :tabs="tabs"
      :loading="loading"
      :show-border="true"
      aria-label="系统管理视图切换"
      @change="requestTabChange"
    >
      <template #actions>
        <div id="system-manage-header-actions" class="system-manage-header-actions"></div>
      </template>
    </PageHeader>

    <div class="system-manage-content">
      <div v-if="userStore.isSuperAdmin" v-show="activeTab === 'overview'" class="tab-panel">
        <KeepAlive>
          <DashboardView v-if="activeTab === 'overview'" ref="dashboardRef" />
        </KeepAlive>
      </div>
      <div v-if="activeTab === 'feedback' && userStore.isSuperAdmin" class="tab-panel">
        <AgentFeedbackList />
      </div>
      <div v-if="activeTab === 'providers'" class="tab-panel">
        <ModelProviderManagePanel ref="providerPanelRef" />
      </div>
      <div v-if="activeTab === 'integration'" class="tab-panel settings-tab-panel">
        <ApiIntegrationPanel ref="apiIntegrationPanelRef" />
      </div>
      <div v-if="activeTab === 'users'" class="tab-panel settings-tab-panel">
        <UserManagementComponent :key="userStore.userRole" />
      </div>
    </div>
  </div>
</template>

<style lang="less" scoped>
.system-manage-view {
  display: flex;
  flex-direction: column;
  min-height: 100%;
  background: var(--bg-page);
  color: var(--gray-1000);

  :deep(.page-header-right) {
    flex: 1 1 320px;
    min-width: 0;
  }

  .system-manage-header-actions {
    display: flex;
    flex: 1 1 auto;
    justify-content: flex-end;
    min-width: 0;
    // 作为容器查询基准，窄宽度下各面板的搜索框收成图标按钮。
    container-type: inline-size;
  }
}

.system-manage-content {
  flex: 1;
  min-height: 0;
  overflow: hidden;

  .tab-panel {
    height: 100%;
    min-height: 0;
    overflow-y: auto;
  }

  .settings-tab-panel {
    display: flex;
    flex-direction: column;
    gap: 24px;
    padding: 16px var(--page-padding) 24px;
  }
}
</style>
