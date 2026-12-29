import { defineStore } from 'pinia'
import { computed, ref, watch } from 'vue'
import { agentApi } from '@/apis'
import { useAgentStore } from '@/modules/agents'
import { useUserStore } from '@/modules/identity'

const isWebSource = (source) => source.kind === 'web'
const isKnowledgeSource = (source) => source.kind === 'knowledge'

/** 读取和标注都可能首次带回知识来源。旧响应只能留下复查标记。 */
function updateSources(entry, version, sources, references) {
  entry.hadKnowledge ||= sources.some(isKnowledgeSource)
  if (version !== entry.readVersion) return false
  entry.sources = sources
  entry.references = references ?? null
  return true
}

/** 有轮次的知识摘录只认本次授权读取，等待或失败时也不能回退到旧摘录。 */
function resolveTurnSources(entry, fallback, agents) {
  const webSources = entry?.sources.filter(isWebSource) ?? []
  if (!entry?.loaded) {
    // 没有轮次的旧消息只记录库名。已打开的侧栏也要跟随可见目录变化。
    let knowledgeChunks = []
    if (!entry && Array.isArray(fallback?.knowledgeChunks) && fallback.knowledgeChunks.length) {
      const names = agents.availableKnowledgeBaseNames
      knowledgeChunks = fallback.knowledgeChunks.filter((chunk) => names.has(chunk?.kb_name))
    }
    const fallbackWeb = Array.isArray(fallback?.webSources) ? fallback.webSources : []
    return { knowledgeChunks, webSources: webSources.length ? webSources : fallbackWeb }
  }
  return {
    knowledgeChunks: entry.sources
      .filter(isKnowledgeSource)
      .map((source) => ({
        kb_id: source.kb_id,
        file_id: source.file_id,
        supports_document_read: source.supports_document_read,
        supports_documents: source.supports_documents,
        content: source.content,
        metadata: {
          source: source.title,
          chunk_id: source.chunk_id,
          start_line: source.start_line,
          end_line: source.end_line
        }
      })),
    webSources
  }
}

/** 按 Thread/Turn 共享标注状态，切换会话时保持请求归属。 */
export const useTurnReferencesStore = defineStore('turnReferences', () => {
  const user = useUserStore()
  const entries = ref({})
  const requests = new WeakMap()

  // 同一轮次的来源随读取权限变化。旧请求只持有旧条目，不会改写新结果。
  watch(() => user.accessIdentity, () => { entries.value = {} }, { flush: 'sync' })

  function getEntry(threadId, turnId) {
    const key = `${threadId}:${turnId}`
    entries.value[key] ||= {
      loaded: false, loading: false, annotating: false, error: '',
      available: false, sources: [], references: null, visible: true,
      hadKnowledge: false, readVersion: 0
    }
    return entries.value[key]
  }

  /** 打开含知识摘录的侧栏时复查共享权限，历史回答和纯网页来源复用已有结果。 */
  async function load(threadId, turnId, { refreshKnowledge = false } = {}) {
    const entry = getEntry(threadId, turnId)
    // 标注也可能首次返回知识摘录，不能只根据已读网页判断是否需要复查。
    const refresh = refreshKnowledge && (entry.hadKnowledge || entry.annotating)
    if (entry.loaded && !refresh) return
    const pending = requests.get(entry)
    if (pending) {
      // 首次打开侧栏和回答共用读取。关闭再打开后，旧请求不能证明仍有权限。
      if (refreshKnowledge && pending.panel) entry.readVersion++
      pending.panel ||= refreshKnowledge
      return pending.promise
    }
    if (entry.loaded) {
      // 复查期间清空知识摘录，保留进行中的标注，防止重复提交。
      entry.loaded = false
      entry.available = false
      entry.sources = entry.sources.filter(isWebSource)
      entry.references = null
    }
    entry.readVersion++
    const scope = entries.value
    const request = { panel: refreshKnowledge }
    requests.set(entry, request)
    request.promise = (async () => {
      entry.loading = true
      entry.error = ''
      try {
        let result, version
        do {
          version = entry.readVersion
          result = await agentApi.getTurnReferences(threadId, turnId)
          if (scope !== entries.value) return
        } while (!updateSources(entry, version, result.sources, result.references))
        entry.available = result.available
        entry.loaded = true
      } catch (error) {
        entry.error = error.message || '来源加载失败'
      } finally {
        entry.loading = false
        requests.delete(entry)
      }
    })()
    return request.promise
  }

  async function annotate(threadId, turnId) {
    const entry = getEntry(threadId, turnId)
    if (entry.annotating) return
    const scope = entries.value
    const version = entry.readVersion
    entry.annotating = true
    entry.error = ''
    try {
      const references = await agentApi.annotateTurnReferences(threadId, turnId)
      if (scope !== entries.value) return
      if (!updateSources(entry, version, references.sources, references)) {
        // 复查可能早于标注落库，只回读当前可见结果。失败或换人后不恢复旧摘录。
        await requests.get(entry)?.promise
        if (entries.value === scope && entry.loaded && entry.available && !entry.references) {
          await load(threadId, turnId, { refreshKnowledge: true })
        }
      }
      entry.visible = true
    } catch (error) {
      if (!entry.error) entry.error = error.message || '来源标注失败，请重试'
    } finally {
      entry.annotating = false
    }
  }

  return { getEntry, load, annotate }
})

/** 回答栏和侧栏共享同一轮来源。身份变化后，隐藏的视图等到重新显示再读取。 */
export function useTurnSources(props, { getTurnId = () => props.turnId, refreshKnowledge = false } = {}) {
  const store = useTurnReferencesStore()
  const agents = useAgentStore()
  const entry = computed(() => {
    const turnId = getTurnId()
    return props.threadId && turnId ? store.getEntry(props.threadId, turnId) : null
  })
  const loadEntry = () => {
    if (entry.value) return store.load(props.threadId, getTurnId(), { refreshKnowledge })
  }
  const annotate = () => {
    if (entry.value) return store.annotate(props.threadId, getTurnId())
  }
  watch([entry, () => props.active], ([, active]) => {
    if (active) void loadEntry()
  }, { immediate: true })
  const displayedSources = computed(() => resolveTurnSources(entry.value, props.sources, agents))
  return { entry, loadEntry, annotate, displayedSources }
}
