<template>
  <div class="extensions-view extension-page-root">
    <PageHeader
      v-if="!isDetailPage"
      v-model:active-key="activeTab"
      title="扩展"
      :tabs="extensionTabs"
      :loading="activeChild?.loading || false"
      :show-border="true"
      aria-label="扩展视图切换"
    >
      <template #actions>
        <div id="extensions-header-actions" class="extensions-header-actions"></div>
      </template>
    </PageHeader>

    <div v-if="!isDetailPage" class="extensions-content">
      <div :key="panelKey" class="tab-panel">
        <component :is="panels[activeTab]" ref="activeChild" />
      </div>
    </div>

    <router-view v-else :key="panelKey" />
  </div>
</template>

<script setup>
import { computed, inject, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { useRoute, useRouter } from 'vue-router'
import { createAsyncPanel } from '@/shared/lib/asyncPanel'
import PageHeader from '@/shared/ui/PageHeader.vue'
import { useUserStore } from '@/modules/identity'

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const knowledgeEnabled = inject('knowledgeEnabled')
const canManageKnowledge = computed(() => userStore.isAdmin && knowledgeEnabled.value === true)
const activeChild = ref(null)
const panels = {
  knowledge: createAsyncPanel(() => import('@/modules/knowledge/ui/KnowledgeCatalog.vue')),
  skills: createAsyncPanel(() => import('@/modules/extensions/ui/SkillCardList.vue')),
  mcp: createAsyncPanel(() => import('@/modules/extensions/ui/McpCardList.vue'))
}

const extensionTabs = computed(() => {
  const tabs = []
  if (canManageKnowledge.value) tabs.push({ key: 'knowledge', label: '知识库' })
  tabs.push({ key: 'skills', label: '技能' })
  tabs.push({ key: 'mcp', label: '连接器' })
  return tabs
})
const allowedTabKeys = computed(() => extensionTabs.value.map((tab) => tab.key))
const activeTab = computed({
  get: () => allowedTabKeys.value.includes(route.query.tab) ? route.query.tab : 'skills',
  set: (tab) => replaceTabQuery(tab)
})

const isKnowledgeDetail = computed(() =>
  ['ExtensionKnowledgeBaseDetail', 'ExtensionEvaluationBenchmarkDetail'].includes(route.name)
)
const isDetailPage = computed(() => {
  return (
    (isKnowledgeDetail.value && canManageKnowledge.value) ||
    ['ExtensionMcpDetail', 'ExtensionSkillDetail'].includes(route.name)
  )
})

/** 切换扩展标签并保留列表链接的其他定位信息。 */
function replaceTabQuery(tab) {
  const query = isKnowledgeDetail.value ? { tab } : { ...route.query, tab }
  delete query.agent
  router.replace({ path: '/extensions', query, hash: isKnowledgeDetail.value ? '' : route.hash })
}

// 列表也持有预览正文和管理操作。登录、角色或部门变化时一起重载，键中不放令牌。
const panelKey = computed(() => [
  isDetailPage.value ? route.path : activeTab.value,
  userStore.sessionRevision,
  userStore.userRole,
  userStore.departmentId
].join(':'))

watch(
  [() => route.fullPath, () => userStore.isAdmin, knowledgeEnabled],
  () => {
    if (isKnowledgeDetail.value && knowledgeEnabled.value === false) {
      replaceTabQuery('skills')
      return
    }
    if (route.name !== 'ExtensionsComp') return

    const tab = route.query.tab
    if (!tab || allowedTabKeys.value.includes(tab)) return
    if (userStore.isAdmin && knowledgeEnabled.value === null) return
    if (tab !== 'knowledge') message.info('该扩展标签不可用，已切换到可访问的标签')
    replaceTabQuery('skills')
  },
  { immediate: true }
)
</script>

<style scoped lang="less">

.extensions-view {
  :deep(.page-header-right) {
    flex: 1 1 320px;
    min-width: 0;
  }

  .extensions-header-actions {
    display: flex;
    flex: 1 1 auto;
    justify-content: flex-end;
    min-width: 0;
    // 作为容器查询基准，窄宽度下各面板的搜索框收成图标按钮。
    container-type: inline-size;
  }

  .extensions-content {
    flex: 1;
    min-height: 0;
    overflow: hidden;

    .tab-panel {
      height: 100%;
      min-height: 0;
      overflow-y: auto;
    }
  }
}
</style>
