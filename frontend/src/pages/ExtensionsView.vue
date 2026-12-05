<template>
  <div class="extensions-view extension-page-root">
    <PageHeader
      v-if="!isDetailPage"
      v-model:active-key="activeTab"
      title="智能体扩展"
      :tabs="extensionTabs"
      :loading="activeChildLoading"
      :show-border="true"
      aria-label="智能体扩展视图切换"
    />

    <div v-if="!isDetailPage" class="extensions-content">
      <div v-if="canManageKnowledge && activeTab === 'knowledge'" class="tab-panel">
        <KnowledgeBaseView ref="knowledgeRef" embedded />
      </div>
      <div v-if="userStore.isAdmin && activeTab === 'tools'" class="tab-panel">
        <ToolsCardList ref="toolsRef" />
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
import { useRoute, useRouter } from 'vue-router'
import ToolsCardList from '@/modules/extensions/ui/ToolsCardList.vue'
import McpCardList from '@/modules/extensions/ui/McpCardList.vue'
import SkillCardList from '@/modules/extensions/ui/SkillCardList.vue'
import PageHeader from '@/shared/ui/PageHeader.vue'
import KnowledgeBaseView from '@/modules/knowledge/ui/KnowledgeCatalog.vue'
import { useUserStore } from '@/modules/identity/model/user'

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()
const knowledgeEnabled = inject('knowledgeEnabled')
const canManageKnowledge = computed(() => userStore.isAdmin && knowledgeEnabled.value === true)
const knowledgeRef = ref(null)
const skillsRef = ref(null)
const mcpRef = ref(null)
const toolsRef = ref(null)

const extensionTabs = computed(() => {
  const tabs = [{ key: 'skills', label: '技能' }]
  if (canManageKnowledge.value) tabs.unshift({ key: 'knowledge', label: '知识库' })
  if (userStore.isAdmin) tabs.push({ key: 'tools', label: '工具' })
  tabs.push({ key: 'mcp', label: '连接器' })
  return tabs
})
const allowedTabKeys = computed(() => extensionTabs.value.map((tab) => tab.key))
const defaultTabKey = computed(() => extensionTabs.value[0].key)

const activeTab = computed({
  get: () => allowedTabKeys.value.includes(route.query.tab) ? route.query.tab : defaultTabKey.value,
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
  // 管理员点选技能时保留选择，能力发现可能会切换默认标签。
  const defaultTabPending = userStore.isAdmin && knowledgeEnabled.value === null
  if (tab === defaultTabKey.value && !defaultTabPending) delete query.tab
  else query.tab = tab
  router.replace({ path: '/extensions', query, hash: isKnowledgeDetail.value ? '' : route.hash })
}

const activeChildLoading = computed(() => {
  const refMap = {
    knowledge: knowledgeRef,
    tools: toolsRef,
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
    replaceTabQuery(defaultTabKey.value)
  },
  { immediate: true }
)
</script>

<style scoped lang="less">

.extensions-view {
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
