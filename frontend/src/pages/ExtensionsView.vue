<template>
  <div class="extensions-view extension-page-root">
    <PageHeader
      v-if="!isDetailPage"
      v-model:active-key="activeTab"
      title="扩展"
      :tabs="extensionTabs"
      :loading="activeChildLoading"
      :show-border="true"
      aria-label="扩展视图切换"
    >
      <template #actions>
        <div id="extensions-header-actions" class="extensions-header-actions"></div>
      </template>
    </PageHeader>

    <div v-if="!isDetailPage" class="extensions-content">
      <div v-if="activeTab === 'agents'" class="tab-panel tab-panel--split">
        <AgentManagePanel ref="agentsRef" :focus-agent="String(route.query.agent || '')" />
      </div>
      <div v-if="activeTab === 'schedules'" class="tab-panel tab-panel--split">
        <ScheduledAgentsView ref="schedulesRef" />
      </div>
      <div v-if="canManageKnowledge && activeTab === 'knowledge'" class="tab-panel">
        <KnowledgeBaseView ref="knowledgeRef" embedded />
      </div>
      <div v-if="activeTab === 'skills'" class="tab-panel">
        <SkillCardList ref="skillsRef" />
      </div>
      <div v-if="activeTab === 'mcp'" class="tab-panel">
        <McpCardList ref="mcpRef" />
      </div>
    </div>

    <router-view v-else :key="route.path" />
  </div>
</template>

<script setup>
import { computed, inject, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import McpCardList from '@/modules/extensions/ui/McpCardList.vue'
import SkillCardList from '@/modules/extensions/ui/SkillCardList.vue'
import AgentManagePanel from '@/modules/agents/ui/AgentManagePanel.vue'
import ScheduledAgentsView from '@/modules/agents/ui/ScheduledAgents.vue'
import PageHeader from '@/shared/ui/PageHeader.vue'
import KnowledgeBaseView from '@/modules/knowledge/ui/KnowledgeCatalog.vue'
import { useUserStore } from '@/modules/identity/model/user'

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const knowledgeEnabled = inject('knowledgeEnabled')
const canManageKnowledge = computed(() => userStore.isAdmin && knowledgeEnabled.value === true)
const agentsRef = ref(null)
const schedulesRef = ref(null)
const knowledgeRef = ref(null)
const skillsRef = ref(null)
const mcpRef = ref(null)

const extensionTabs = computed(() => {
  const tabs = [{ key: 'agents', label: '专家智能体' }, { key: 'schedules', label: '计划任务' }]
  if (canManageKnowledge.value) tabs.push({ key: 'knowledge', label: '知识库' })
  tabs.push({ key: 'skills', label: '技能' })
  tabs.push({ key: 'mcp', label: '连接器' })
  return tabs
})
const allowedTabKeys = computed(() => extensionTabs.value.map((tab) => tab.key))
const defaultTabKey = computed(() => extensionTabs.value[0].key)
// 无标签时落在默认标签；失效标签与下方守卫的改写落点一致，避免先渲染别的面板再跳走。
const resolveTab = (query) => {
  if (!query.tab) return defaultTabKey.value
  return allowedTabKeys.value.includes(query.tab) ? query.tab : 'skills'
}

const activeTab = computed({
  get: () => resolveTab(route.query),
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
  const query = isKnowledgeDetail.value ? {} : { ...route.query }
  if (tab === defaultTabKey.value) delete query.tab
  else query.tab = tab
  // 智能体编辑器只在专家智能体标签里打开，离开时不能留下目标智能体。
  if (tab !== 'agents') delete query.agent
  router.replace({ path: '/extensions', query, hash: isKnowledgeDetail.value ? '' : route.hash })
}

/** 离开智能体标签或换编辑对象前，先让内联编辑器处理未保存草稿。 */
onBeforeRouteUpdate((to) => {
  if (activeTab.value !== 'agents') return true
  const staysOnAgents =
    to.name === 'ExtensionsComp' &&
    resolveTab(to.query) === 'agents' &&
    to.query.agent === route.query.agent
  if (staysOnAgents) return true
  return agentsRef.value?.beforeLeave?.() ?? true
})

const activeChildLoading = computed(() => {
  const refMap = {
    agents: agentsRef,
    schedules: schedulesRef,
    knowledge: knowledgeRef,
    skills: skillsRef,
    mcp: mcpRef
  }
  const child = refMap[activeTab.value]
  return child?.value?.loading || false
})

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

    // 智能体列表与内联详情各自滚动，容器查询按面板实际宽度切换分栏。
    .tab-panel--split {
      display: flex;
      flex-direction: column;
      overflow: hidden;
      container-type: inline-size;
    }
  }
}
</style>
