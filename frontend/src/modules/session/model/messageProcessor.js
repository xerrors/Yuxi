import { normalizeArtifacts } from './artifacts.js'
import {
  getToolCallId,
  getToolCallStatus,
  parseToolCallArgs,
  parseToolCallResult
} from './toolCallProjection.js'

const TERMINAL_STATUSES = new Set(['completed', 'failed', 'cancelled', 'interrupted'])

function* assistantToolCalls(group) {
  if (!Array.isArray(group?.messages)) return
  for (const message of group.messages) {
    if (message?.type === 'ai' && Array.isArray(message.tool_calls)) yield* message.tool_calls
  }
}

const byScore = (a, b) => (b.score ?? -Infinity) - (a.score ?? -Infinity)

function collectKnowledgeChunks(chunks, kbName, result) {
  const hits = Array.isArray(result) ? result : result?.data?.chunks
  if (!Array.isArray(hits)) return
  for (const hit of hits) {
    const content = typeof hit?.content === 'string' ? hit.content.trim() : ''
    if (!content) continue
    const metadata = hit.metadata ?? {}
    const chunkId = typeof metadata.chunk_id === 'string' && metadata.chunk_id
    const key = `${kbName}::${chunkId || content}`
    if (chunks.has(key)) continue
    chunks.set(key, {
      kb_name: kbName,
      content,
      score: typeof hit.score === 'number' ? hit.score : null,
      metadata: {
        source: metadata.source || '',
        file_id: metadata.file_id || '',
        chunk_id: metadata.chunk_id || '',
        chunk_index: metadata.chunk_index
      }
    })
  }
}

function collectWebSources(sources, toolName, result) {
  if (!Array.isArray(result?.results)) return
  for (const item of result.results) {
    const title = typeof item?.title === 'string' ? item.title.trim() : ''
    const url = typeof item?.url === 'string' ? item.url.trim() : ''
    if (!title || !url || sources.has(url)) continue
    sources.set(url, {
      tool_name: toolName,
      title,
      url,
      score: typeof item.score === 'number' ? item.score : null,
      content: item.relevant_content || item.snippet || (typeof item.content === 'string' ? item.content : ''),
      score_max: item.score_max,
      published_date: typeof item.published_date === 'string' ? item.published_date : ''
    })
  }
}

/** 会话展示使用的消息分组、交付物和来源。 */
export class MessageProcessor {
  /** 按 Run 分组。工具输出关联和恢复输入过滤由 itemsToMessages 负责。 */
  static convertServerHistoryToMessages(serverHistory, runs = []) {
    const runGroups = runs.map((run) => ({
      run,
      messages: [],
      status: TERMINAL_STATUSES.has(run.status) ? 'finished' : 'loading'
    }))
    const byRunId = new Map(runGroups.map((group) => [group.run.id, group]))

    for (const item of serverHistory) {
      const runId = item.run_id
      let group = runId ? byRunId.get(runId) : null
      if (!group) {
        group = { messages: [], status: 'loading' }
        runGroups.push(group)
        if (runId) byRunId.set(runId, group)
      }
      group.messages.push(item)
      if (!group.run && item.type === 'ai') group.status = 'finished'
    }

    runGroups.sort((left, right) => {
      const leftTime = left.run?.timing?.created_at || left.messages[0]?.created_at || ''
      const rightTime = right.run?.timing?.created_at || right.messages[0]?.created_at || ''
      return leftTime.localeCompare(rightTime)
    })
    return runGroups
  }

  /** 交付物只取本组成功登记的文件路径。 */
  static extractArtifactsFromMessageGroup(group) {
    const artifacts = []
    for (const call of assistantToolCalls(group)) {
      if (getToolCallId(call) !== 'present_artifacts' || getToolCallStatus(call) !== 'completed') continue
      const paths = parseToolCallArgs(call)?.filepaths
      if (!Array.isArray(paths)) continue
      for (const path of paths) {
        if (typeof path === 'string') artifacts.push(path)
      }
    }
    return normalizeArtifacts(artifacts)
  }

  /** 旧消息缺少来源列表时，从工具结果提取摘录。只接受当前可见库名，重复命中保留首条。 */
  static extractSourcesFromMessageGroup(group, knowledgeBaseNames) {
    const chunks = new Map()
    const sources = new Map()
    for (const call of assistantToolCalls(group)) {
      if (call?.tool_call_result?.content == null) continue
      const name = getToolCallId(call)
      const isKnowledgeBase = knowledgeBaseNames?.has(name)
      const isWebSearch = /(?:web|tavily|doubao)_search/i.test(name)
      if (!isKnowledgeBase && !isWebSearch) continue
      const result = parseToolCallResult(call)
      if (isKnowledgeBase) collectKnowledgeChunks(chunks, name, result)
      if (isWebSearch) collectWebSources(sources, name, result)
    }
    return {
      knowledgeChunks: [...chunks.values()].sort(byScore),
      webSources: [...sources.values()].sort(byScore)
    }
  }

  /** 保持渲染和列表拆分使用同一套正文与推理规则。 */
  static parseAssistantMessageBody(message) {
    return {
      content: typeof message?.content === 'string' ? message.content.trim() : '',
      reasoningContent: message?.reasoning_content || ''
    }
  }
}
