import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import { agentApi, knowledgeBaseApi, toolApi } from '@/apis'
import { useUserStore } from '@/modules/identity'
import { handleChatError } from '@/shared/lib/errorHandler'
import { normalizeAgentConfigurableItems } from '@/modules/agents/model/agentConfigUtils'

export const BUILTIN_AGENT_ID = 'default-chatbot'

export function isBuiltinAgent(agent) {
  return agent?.is_builtin || agent?.agent_id === BUILTIN_AGENT_ID
}

function sortAgents(agents) {
  return [...agents].sort((a, b) => {
    if (!!a.is_default !== !!b.is_default) return a.is_default ? -1 : 1
    if (isBuiltinAgent(a) !== isBuiltinAgent(b)) return isBuiltinAgent(a) ? -1 : 1
    return String(a.name || a.agent_id).localeCompare(String(b.name || b.agent_id), 'zh-CN')
  })
}

function getPreferredAgentId(agents, persistedId) {
  const chatAgents = agents.filter((agent) => agent.can_run)
  if (persistedId && chatAgents.some((agent) => agent.agent_id === persistedId)) return persistedId
  return chatAgents.find((agent) => agent.is_default)?.agent_id || chatAgents[0]?.agent_id || null
}

export const useAgentStore = defineStore(
  'agent',
  () => {
    const user = useUserStore()
    const agents = ref([])
    const selectedAgentId = ref(null)

    const availableKnowledgeBases = ref([])
    // 完整工具元数据（含 builtin / knowledge 等全部分类的 display_name），用于工具名称展示映射
    const toolMetadata = ref([])

    const agentDetails = ref({})

    const isLoadingAgents = ref(false)
    const isLoadingConfig = ref(false)
    const error = ref(null)
    const isInitialized = ref(false)
    let generation = 0

    const selectedAgent = computed(() => {
      const agentId = selectedAgentId.value
      return agentId
        ? agentDetails.value[agentId] || agents.value.find((a) => a.agent_id === agentId) || null
        : null
    })

    const configurableItems = computed(() =>
      normalizeAgentConfigurableItems(selectedAgent.value?.configurable_items)
    )

    const availableTools = computed(() => configurableItems.value.tools?.options || [])

    /** 加载消息来源展示所需的知识库名称。 */
    async function fetchAccessibleKnowledgeBases() {
      const currentGeneration = generation
      try {
        const response = await knowledgeBaseApi.getAccessibleKnowledgeBases()
        if (currentGeneration !== generation) return
        availableKnowledgeBases.value = response.knowledge_bases || []
      } catch (e) {
        if (currentGeneration !== generation) return
        console.warn('Failed to fetch accessible knowledge bases:', e)
        availableKnowledgeBases.value = []
      }
    }

    async function fetchToolMetadata() {
      const currentGeneration = generation
      try {
        const result = await toolApi.getTools()
        if (currentGeneration !== generation) return
        toolMetadata.value = result?.data || []
      } catch (e) {
        if (currentGeneration !== generation) return
        console.warn('Failed to fetch tool metadata:', e)
        toolMetadata.value = []
      }
    }

    let initializationPromise = null

    /** 目录初始化的所有调用者等待同一个准备过程。 */
    function initialize() {
      if (isInitialized.value) return Promise.resolve()
      if (initializationPromise) return initializationPromise
      const currentGeneration = generation
      initializationPromise = initializeDirectory(currentGeneration).finally(() => {
        if (currentGeneration === generation) initializationPromise = null
      })
      return initializationPromise
    }

    /** 加载目录并准备当前智能体的详情。 */
    async function initializeDirectory(currentGeneration) {
      // 历史消息也需要这些名称，目录或默认详情加载失败时仍可独立获取。
      void fetchAccessibleKnowledgeBases()
      void fetchToolMetadata()
      try {
        await fetchAgents()

        if (currentGeneration !== generation) return
        const targetAgentId = getPreferredAgentId(agents.value, selectedAgentId.value)
        if (targetAgentId) {
          await selectAgent(targetAgentId)
        }
        if (currentGeneration !== generation) return
        isInitialized.value = true
      } catch (err) {
        if (currentGeneration !== generation) return
        console.error('Failed to initialize agent store:', err)
        handleChatError(err, 'initialize')
        error.value = err.message
      }
    }

    async function fetchAgents({ notify = true } = {}) {
      const currentGeneration = generation
      isLoadingAgents.value = true
      error.value = null
      try {
        const response = await agentApi.getAgents()
        if (currentGeneration !== generation) return
        agents.value = sortAgents(response.agents || [])
      } catch (err) {
        if (currentGeneration !== generation) return
        console.error('Failed to fetch agents:', err)
        if (notify) handleChatError(err, 'fetch')
        error.value = err.message
        throw err
      } finally {
        if (currentGeneration === generation) isLoadingAgents.value = false
      }
    }

    async function fetchAgentDetail(agentId, forceRefresh = false, { notify = true } = {}) {
      const currentGeneration = generation
      if (!agentId) return null
      if (!forceRefresh && agentDetails.value[agentId]) return agentDetails.value[agentId]

      error.value = null
      try {
        const response = await agentApi.getAgentDetail(agentId)
        if (currentGeneration !== generation) return null
        const agent = response.agent || response
        agentDetails.value[agent.agent_id] = agent
        return agent
      } catch (err) {
        if (currentGeneration !== generation) return null
        console.error(`Failed to fetch agent detail for ${agentId}:`, err)
        if (notify) handleChatError(err, 'fetch')
        error.value = err.message
        throw err
      }
    }

    async function selectAgent(agentId) {
      const currentGeneration = generation
      if (!agentId) return
      isLoadingConfig.value = true
      try {
        if (!agentDetails.value[agentId]) await fetchAgentDetail(agentId)
        if (currentGeneration !== generation) return
        selectedAgentId.value = agentId
      } finally {
        if (currentGeneration === generation) isLoadingConfig.value = false
      }
    }

    /** 用服务端保存的定义更新详情和目录顺序。 */
    function cacheSavedAgent(agent) {
      if (!agent?.agent_id) return
      agentDetails.value[agent.agent_id] = agent
      agents.value = sortAgents([
        agent,
        ...agents.value.filter((item) => item.agent_id !== agent.agent_id)
      ])
    }

    async function createAgent(payload, skillFile = null) {
      const currentGeneration = generation
      const { agent } = await agentApi.createAgent(payload, skillFile)
      if (currentGeneration === generation) cacheSavedAgent(agent)
      return agent
    }

    async function updateAgentProfile(agentId, payload) {
      const currentGeneration = generation
      const { agent } = await agentApi.updateAgent(agentId, payload)
      if (currentGeneration === generation) cacheSavedAgent(agent)
      return agent
    }

    async function deleteAgent(agentId) {
      const currentGeneration = generation
      await agentApi.deleteAgent(agentId)
      if (currentGeneration !== generation) return
      agents.value = agents.value.filter((item) => item.agent_id !== agentId)
      delete agentDetails.value[agentId]
      if (selectedAgentId.value === agentId) {
        selectedAgentId.value = null
        const nextAgentId = getPreferredAgentId(agents.value)
        // 详情加载自行提示错误，删除已提交。
        if (nextAgentId) await selectAgent(nextAgentId).catch(() => {})
      }
    }

    function reset() {
      // 身份重置使旧账户的异步响应失效，后续入口开始新的初始化。
      generation += 1
      initializationPromise = null
      agents.value = []
      selectedAgentId.value = null
      availableKnowledgeBases.value = []
      toolMetadata.value = []
      agentDetails.value = {}
      isLoadingAgents.value = false
      isLoadingConfig.value = false
      error.value = null
      isInitialized.value = false
    }

    watch(() => user.sessionRevision, reset, { flush: 'sync' })

    return {
      agents,
      selectedAgentId,
      availableKnowledgeBases,
      toolMetadata,
      agentDetails,
      isLoadingAgents,
      isLoadingConfig,
      error,
      isInitialized,
      selectedAgent,
      configurableItems,
      availableTools,
      initialize,
      fetchAgents,
      fetchAgentDetail,
      selectAgent,
      createAgent,
      updateAgentProfile,
      deleteAgent,
      reset
    }
  },
  {
    persist: {
      key: 'agent-store',
      storage: typeof localStorage === 'undefined' ? undefined : localStorage,
      pick: ['selectedAgentId']
    }
  }
)
