import { computed, onWatcherCleanup, ref, watch } from 'vue'
import { message } from 'ant-design-vue'
import { mcpApi } from '@/apis/mcp_api'
import { getSessionMentionResources } from '@/apis/mention_api'

/** 同步清空旧目录，同一次登录或资料更新完成后只发起最后一轮请求。 */
async function loadDirectory(target, load, errorText) {
  const controller = new AbortController()
  onWatcherCleanup(() => controller.abort())
  await Promise.resolve()
  if (controller.signal.aborted) return
  try {
    const result = await load(controller.signal)
    if (!controller.signal.aborted) target.value = result
  } catch {
    if (!controller.signal.aborted) message.error(errorText)
  }
}

/** 连接器属于当前账号，其他候选取会话快照，只有草稿使用智能体目录。 */
export function useSessionMentionResources(threadId, active, accessIdentity) {
  const sessionResources = ref(null)
  const mcpServers = ref([])
  const identity = computed(() => active.value && accessIdentity.value.token ? accessIdentity.value : null)
  const options = { immediate: true, flush: 'sync' }

  watch([identity, threadId], ([account, id]) => {
    sessionResources.value = id ? {} : null
    if (!account || !id) return
    return loadDirectory(
      sessionResources,
      (signal) => getSessionMentionResources(id, signal),
      '会话资源列表加载失败，请重新打开对话重试'
    )
  }, options)

  watch(identity, (account) => {
    mcpServers.value = []
    if (!account) return
    return loadDirectory(
      mcpServers,
      async (signal) => (await mcpApi.getMcpServers({ directOnly: true, signal })).data || [],
      '连接器列表加载失败，请重新打开对话重试'
    )
  }, options)

  return { sessionResources, mcpServers }
}
