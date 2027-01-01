import { defineStore } from 'pinia'
import { ref, shallowRef, computed, watch } from 'vue'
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
    // 时间线和历史来源面板共用可见库名，目录变化时重建。
    const availableKnowledgeBaseNames = computed(() => new Set(
      availableKnowledgeBases.value.map((kb) => kb?.name).filter((name) => typeof name === 'string' && name.trim())
    ))
    // 完整工具元数据（含 builtin / knowledge 等全部分类的 display_name），用于工具名称展示映射
    const toolMetadata = ref([])

    const agentDetails = ref({})
    const detailRequests = new Map()

    const isLoadingAgents = ref(false)
    const pendingSelection = shallowRef(null)
    const isLoadingConfig = computed(() => Boolean(pendingSelection.value))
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
        const response = await knowledgeBaseApi.getAccessibleKnowledgeBases(user.accessIdentity)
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
    let directoryRequest = null
    let directoryLoaded = false

    /** 目录初始化的所有调用者等待同一个准备过程。 */
    function initialize({ permissionsChanged = false } = {}) {
      if (isInitialized.value) return Promise.resolve()
      if (initializationPromise) return initializationPromise
      const currentGeneration = generation
      initializationPromise = initializeDirectory(currentGeneration, permissionsChanged).finally(() => {
        if (currentGeneration === generation) initializationPromise = null
      })
      return initializationPromise
    }

    /** 加载目录并准备当前智能体的详情。 */
    async function initializeDirectory(currentGeneration, permissionsChanged) {
      // 登录和刷新资料会逐项写入角色、部门，等两项写完再请求一次。
      if (permissionsChanged) {
        await Promise.resolve()
        if (currentGeneration !== generation) return
      }
      // 历史消息也需要这些名称，目录或默认详情加载失败时仍可独立获取。
      void fetchAccessibleKnowledgeBases()
      if (!permissionsChanged || !toolMetadata.value.length) void fetchToolMetadata()
      try {
        await fetchAgents()
        if (currentGeneration !== generation) return
        isInitialized.value = true
      } catch (err) {
        if (currentGeneration !== generation) return
        console.error('Failed to initialize agent store:', err)
        handleChatError(err, 'initialize')
        error.value = err.message
      }
    }

    /** 管理页和导航共用在途读取，完成后允许再次刷新。 */
    function fetchAgents({ notify = true } = {}) {
      if (directoryRequest) return directoryRequest.promise
      const request = { changed: new Set() }
      directoryRequest = request
      request.promise = loadAgents(request, notify)
      return request.promise
    }

    async function loadAgents(request, notify) {
      isLoadingAgents.value = true
      error.value = null
      try {
        const response = await agentApi.getAgents()
        if (directoryRequest !== request) return
        let items = response.agents || []
        // 请求发出后已写入的条目以保存结果为准，其他条目仍取服务端目录。
        if (request.changed.size) {
          const changed = (agent) => request.changed.has(agent.agent_id)
          items = items.filter((agent) => !changed(agent)).concat(agents.value.filter(changed))
        }
        agents.value = sortAgents(items)
        directoryLoaded = true
      } catch (err) {
        if (directoryRequest !== request) return
        console.error('Failed to fetch agents:', err)
        if (notify) handleChatError(err, 'fetch')
        error.value = err.message
        throw err
      } finally {
        if (directoryRequest === request) {
          directoryRequest = null
          isLoadingAgents.value = false
        }
      }
      await selectPreferredAgent()
    }

    /** 面板可共享正在刷新的详情，主动强刷会接管旧请求的所有等待者。 */
    async function fetchAgentDetail(agentId, forceRefresh = false, { notify = true, joinPending = false } = {}) {
      if (!agentId) return null
      const group = detailRequests.get(agentId) || { count: 0 }
      const pending = group.latest
      if (pending && !pending.done && (!forceRefresh || joinPending)) return pending.promise
      if (!forceRefresh && agentDetails.value[agentId]) return agentDetails.value[agentId]

      const request = {}
      group.latest = request
      group.count++
      detailRequests.set(agentId, group)
      request.promise = loadAgentDetail(agentId, request, notify)
      try {
        return await request.promise
      } finally {
        // 旧请求可能跨过多轮强刷，最后一个请求结束前保留最新结果。
        request.done = true
        group.count--
        if (!group.count && detailRequests.get(agentId) === group) detailRequests.delete(agentId)
      }
    }

    async function loadAgentDetail(agentId, request, notify) {
      const currentGeneration = generation
      error.value = null
      const [result] = await Promise.allSettled([agentApi.getAgentDetail(agentId)])
      if (currentGeneration !== generation) return null
      const latest = detailRequests.get(agentId)?.latest
      if (latest !== request) return latest?.promise ?? agentDetails.value[agentId] ?? null
      if (result.status === 'rejected') {
        const err = result.reason
        console.error(`Failed to fetch agent detail for ${agentId}:`, err)
        if (notify) handleChatError(err, 'fetch')
        error.value = err.message
        throw err
      }
      const agent = result.value.agent || result.value
      agentDetails.value[agent.agent_id] = agent
      return agent
    }

    const canSelect = (agentId) =>
      !directoryLoaded || agents.value.some((agent) => agent.agent_id === agentId && agent.can_run)

    /** 完整目录只约束草稿，已有会话仍使用原绑定和详情。 */
    async function selectPreferredAgent() {
      const target = getPreferredAgentId(agents.value, selectedAgentId.value)
      if (target !== selectedAgentId.value) selectedAgentId.value = null
      const pending = pendingSelection.value
      if (pending && canSelect(pending.agentId)) return pending.request
      pendingSelection.value = null
      if (target && (!selectedAgentId.value || !agentDetails.value[target])) await selectAgent(target)
    }

    /** 后一次选择接管草稿。旧请求可填充详情缓存，不能改选或结束新请求的加载。 */
    async function selectAgent(agentId) {
      if (!agentId || !canSelect(agentId)) return
      const selection = { agentId, request: fetchAgentDetail(agentId) }
      pendingSelection.value = selection
      try {
        await selection.request
        if (pendingSelection.value !== selection || !agentDetails.value[agentId]) return
        selectedAgentId.value = agentId
      } finally {
        if (pendingSelection.value === selection) pendingSelection.value = null
      }
    }

    /** 同步已提交的新增、编辑和删除，防止先前的目录或详情覆盖它。 */
    function applyAgentChange(agentId, agent) {
      if (!agentId) return
      directoryRequest?.changed.add(agentId)
      detailRequests.delete(agentId)
      const others = agents.value.filter((item) => item.agent_id !== agentId)
      if (agent) {
        agentDetails.value[agentId] = agent
        agents.value = sortAgents([agent, ...others])
      } else {
        delete agentDetails.value[agentId]
        agents.value = others
      }
    }

    async function createAgent(payload, skillFile = null) {
      const currentGeneration = generation
      const { agent } = await agentApi.createAgent(payload, skillFile)
      if (currentGeneration === generation) applyAgentChange(agent?.agent_id, agent)
      return agent
    }

    async function updateAgentProfile(agentId, payload) {
      const currentGeneration = generation
      const { agent } = await agentApi.updateAgent(agentId, payload)
      if (currentGeneration === generation) applyAgentChange(agent?.agent_id, agent)
      return agent
    }

    async function deleteAgent(agentId) {
      const currentGeneration = generation
      await agentApi.deleteAgent(agentId)
      if (currentGeneration !== generation) return
      applyAgentChange(agentId, null)
      if (selectedAgentId.value === agentId) {
        selectedAgentId.value = null
        // 详情加载自行提示错误，删除已提交。
        await selectPreferredAgent().catch(() => {})
      }
    }

    function reset({ sameSession = false } = {}) {
      // 身份重置使旧账户的异步响应失效，后续入口开始新的初始化。
      generation += 1
      initializationPromise = null
      directoryRequest = null
      directoryLoaded = false
      agents.value = []
      availableKnowledgeBases.value = []
      if (!sameSession) {
        selectedAgentId.value = null
        toolMetadata.value = []
      }
      agentDetails.value = {}
      detailRequests.clear()
      isLoadingAgents.value = false
      pendingSelection.value = null
      error.value = null
      isInitialized.value = false
    }

    watch(
      () => user.accessIdentity,
      (account, previous) => {
        const sameSession = Boolean(account.token) && account.sessionRevision === previous.sessionRevision
        const refresh = sameSession && (isInitialized.value || initializationPromise)
        reset({ sameSession })
        if (refresh) void initialize({ permissionsChanged: true })
      },
      { flush: 'sync' }
    )

    return {
      agents,
      selectedAgentId,
      availableKnowledgeBases,
      availableKnowledgeBaseNames,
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
