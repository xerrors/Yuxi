import { ref } from 'vue'
import { useUserStore } from '@/modules/identity'
import { defineStore } from 'pinia'
import { threadApi } from '@/apis'
import { handleChatError } from '@/shared/lib/errorHandler'
import { createThreadDraftStore } from './thread_draft'
import { useChatUIStore } from './chatUI'

const PAGE_SIZE = 100
export const useChatThreadsStore = defineStore('chatThreads', () => {
  const threads = ref([])
  const hasLoadedThreads = ref(false)
  const threadsLoadError = ref('')
  const threadCreationInFlight = ref(false)
  const hasMoreThreads = ref(true)
  const isLoadingMoreThreads = ref(false)
  const userStore = useUserStore()
  let after = null
  let threadListOperation = Promise.resolve()
  let sidebarPages = new Map()
  userStore.onSessionChange(() => {
    threadListOperation = Promise.resolve()
    sidebarPages = new Map()
    threads.value = []
    threadCreationInFlight.value = false
    hasLoadedThreads.value = false
    threadsLoadError.value = ''
    hasMoreThreads.value = true
    isLoadingMoreThreads.value = false
    after = null
  })

  /** 同一次登录的列表读写排队，开始操作和发布回执时都核对发起者。 */
  const withThreadListUpdate = (operation, success, failure) => {
    const session = userStore.loginSession
    const next = threadListOperation.catch(() => {}).then(() => session.run(operation, success, failure))
    threadListOperation = next
    return next
  }

  /** 新建期间暂停导航，旧身份完成请求后只释放自己的占用。 */
  const beginThreadCreation = () => {
    threadCreationInFlight.value = true
    return userStore.loginSession.guard(() => { threadCreationInFlight.value = false })
  }

  /** 更新当前列表中的摘要，详情和协作成员读取不插入条目。 */
  const updateThreadSummary = (threadId, summary) => {
    const index = threads.value.findIndex((item) => item.id === threadId)
    if (index === -1 || !summary) return
    if (summary.yuxi?.archived) {
      threads.value.splice(index, 1)
      return
    }
    const previous = threads.value[index]
    threads.value[index] = { ...previous, ...summary, yuxi: { ...previous.yuxi, ...summary.yuxi } }
  }

  const markThreadViewed = async (threadId) => {
    if (!threadId) return
    return userStore.loginSession.run(
      () => threadApi.markThreadViewed(threadId),
      (thread) => thread?.yuxi ? thread : null,
      (error) => {
        console.warn(`Failed to mark thread viewed: ${threadId}`, error)
        return null
      }
    )
  }

  /** 列表写操作可能耗时，轮到后台刷新时再确认侧栏仍需更新。 */
  const syncThreadStatuses = (agentId = null, shouldRefresh = () => true) =>
    withThreadListUpdate(
      () => shouldRefresh() && fetchSidebarPages(agentId, shouldRefresh),
      (pages) => {
        if (!pages) return
        const [page, pinnedThreads] = pages
        const statusById = new Map(
          [...page.data, ...pinnedThreads].map((thread) => [thread.id, thread])
        )
        threads.value = threads.value.map((thread) => {
          const latestStatus = statusById.get(thread.id)
          if (!latestStatus) return thread
          return {
            ...thread,
            status: latestStatus.status,
            yuxi: { ...thread.yuxi, ...latestStatus.yuxi }
          }
        })
      },
      (error) => console.warn('Failed to sync thread statuses:', error)
    )

  const loadThreads = (agentId = null) =>
    withThreadListUpdate(
      () => {
        threadsLoadError.value = ''
        return fetchSidebarPages(agentId)
      },
      ([fetchedThreads, pinnedThreads]) => {
        const loaded = new Map(
          [...fetchedThreads.data, ...pinnedThreads].map((thread) => [thread.id, thread])
        )
        threads.value = [...loaded.values()]
        after = fetchedThreads.last_id
        hasMoreThreads.value = fetchedThreads.has_more
        hasLoadedThreads.value = true
        return threads.value
      },
      (error) => {
        if (!hasLoadedThreads.value) threadsLoadError.value = '对话加载失败'
        console.error('Failed to fetch threads:', error)
        handleChatError(error, 'fetch')
        throw error
      }
    )

  const loadMoreThreads = async (agentId = null) => {
    if (isLoadingMoreThreads.value || !hasMoreThreads.value) return

    isLoadingMoreThreads.value = true
    const finish = userStore.loginSession.guard(() => { isLoadingMoreThreads.value = false })
    return withThreadListUpdate(
      () => threadApi.getThreads(agentId, PAGE_SIZE, after),
      (page) => {
        const existingIds = new Set(threads.value.map((thread) => thread.id))
        threads.value.push(...page.data.filter((thread) => !existingIds.has(thread.id)))
        after = page.last_id
        hasMoreThreads.value = page.has_more
      },
      (error) => {
        console.error('Failed to load more chats:', error)
        handleChatError(error, 'fetch')
      }
    ).finally(finish)
  }

  /** 后台翻页中断时保留上次完整缓存。用户主动读取始终取完所有置顶页。 */
  const fetchSidebarPages = async (agentId, shouldRefresh) => {
    const pageCache = { previous: sidebarPages, next: new Map() }
    const [page, firstPinned] = await Promise.all([
      threadApi.getThreads(agentId, PAGE_SIZE, undefined, { pageCache }),
      threadApi.getThreads(agentId, PAGE_SIZE, null, { isPinned: true, pageCache })
    ])
    const pinned = [...firstPinned.data]
    let pinnedPage = firstPinned
    while (pinnedPage.has_more && sidebarPages === pageCache.previous) {
      if (shouldRefresh && !shouldRefresh()) return null
      pinnedPage = await threadApi.getThreads(agentId, PAGE_SIZE, pinnedPage.last_id, {
        isPinned: true,
        pageCache
      })
      pinned.push(...pinnedPage.data)
    }
    if (sidebarPages === pageCache.previous) sidebarPages = pageCache.next
    return [page, pinned]
  }

  const reportFailure = (action) => (error) => {
    handleChatError(error, action)
    throw error
  }

  const createThread = async (agentId, title = null, metadata = {}, options = {}) => {
    if (!agentId) return null
    return withThreadListUpdate(
      () => threadApi.createThread(agentId, title, metadata, options),
      (thread) => {
        if (thread) threads.value = [thread, ...threads.value.filter((item) => item.id !== thread.id)]
        return thread
      },
      reportFailure('create')
    )
  }

  const archiveThread = async (threadId) => {
    if (!threadId) return
    return withThreadListUpdate(
      () => threadApi.archiveThread(threadId),
      (archived) => {
        threads.value = threads.value.filter((thread) => thread.id !== threadId)
        createThreadDraftStore(userStore.userId).remove(threadId)
        if (useChatUIStore().lastThreadId === threadId) useChatUIStore().lastThreadId = null
        return archived
      },
      reportFailure('archive')
    )
  }

  const removeThreadsByProject = (projectId) => {
    if (!projectId) return []
    const removedIds = []
    const remainingThreads = []
    for (const thread of threads.value) {
      if (thread.yuxi.project_id !== projectId) {
        remainingThreads.push(thread)
        continue
      }
      removedIds.push(thread.id)
    }
    if (!removedIds.length) return []

    threads.value = remainingThreads
    const drafts = createThreadDraftStore(userStore.userId)
    removedIds.forEach((threadId) => drafts.remove(threadId))
    if (removedIds.includes(useChatUIStore().lastThreadId)) useChatUIStore().lastThreadId = null
    return removedIds
  }

  const updateThread = async (threadId, title, isPinned, toolApprovalMode, modelSpec) => {
    if (!threadId) return
    const normalizedTitle = title ? String(title).replace(/\s+/g, ' ').trim().slice(0, 255) : null
    if (title && !normalizedTitle) return
    if (
      !normalizedTitle &&
      isPinned === undefined &&
      toolApprovalMode === undefined &&
      modelSpec === undefined
    )
      return

    return withThreadListUpdate(
      () => threadApi.updateThread(threadId, normalizedTitle, isPinned, toolApprovalMode, modelSpec),
      (updatedThread) => {
        updateThreadSummary(threadId, {
          yuxi: { title: updatedThread.yuxi.title, is_pinned: updatedThread.yuxi.is_pinned }
        })
        return updatedThread
      },
      reportFailure('update')
    )
  }

  return {
    threads,
    hasLoadedThreads,
    threadsLoadError,
    threadCreationInFlight,
    hasMoreThreads,
    isLoadingMoreThreads,
    beginThreadCreation,
    updateThreadSummary,
    markThreadViewed,
    syncThreadStatuses,
    withThreadListUpdate,
    loadThreads,
    loadMoreThreads,
    createThread,
    archiveThread,
    removeThreadsByProject,
    updateThread
  }
})
