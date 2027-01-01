import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { useUserStore } from '@/modules/identity'

export const useChatUIStore = defineStore(
  'chatUI',
  () => {
    // ==================== 聊天界面 UI 状态 ====================
    // 应用侧边栏折叠态
    const sidebarCollapsed = ref(false)
    const navigationByUser = ref({})
    const userStore = useUserStore()
    const navigation = computed(() => navigationByUser.value?.[String(userStore.userId)] || {})
    const lastThreadId = computed({
      get: () =>
        userStore.userId != null && typeof navigation.value.lastThreadId === 'string'
          ? navigation.value.lastThreadId || null
          : null,
      set: (threadId) => updateNavigation({ lastThreadId: threadId || null })
    })
    // 旧版会在切换主栏时写入 sessionsPinned=false，无法据此判断主动收起。
    const sessionsAutoPin = computed({
      get: () => userStore.userId == null || navigation.value.sessionsAutoPin !== false,
      set: (enabled) => updateNavigation({ sessionsAutoPin: enabled })
    })
    const sessionPeekOpen = ref(false)
    const projectsExpanded = ref(true)
    const recentExpanded = ref(true)
    const expandedProjects = ref(new Set())
    const projectVisibleCounts = ref({})
    const navigationScrollTop = ref(0)
    const projectPendingId = ref(null)
    // 首页输入只在本次登录的路由跳转中交接，不参与持久化。
    let entryDraft = ''
    function saveEntryDraft(text) {
      entryDraft = userStore.isLoggedIn && userStore.userId ? text : ''
    }
    function takeEntryDraft() {
      const text = entryDraft
      entryDraft = ''
      return text
    }

    userStore.onSessionChange(() => {
      entryDraft = ''
      sessionPeekOpen.value = false
      projectPendingId.value = null
      projectsExpanded.value = true
      recentExpanded.value = true
      expandedProjects.value = new Set()
      projectVisibleCounts.value = {}
      navigationScrollTop.value = 0
    })

    /** 按已认证账号保存导航偏好，不复用其他账号的线程或展开状态。 */
    function updateNavigation(patch) {
      if (userStore.userId == null) return
      navigationByUser.value = {
        ...navigationByUser.value,
        [String(userStore.userId)]: {
          ...navigation.value,
          ...patch
        }
      }
    }

    return {
      // 状态
      sidebarCollapsed,
      navigationByUser,
      lastThreadId,
      sessionsAutoPin,
      sessionPeekOpen,
      projectsExpanded,
      recentExpanded,
      expandedProjects,
      projectVisibleCounts,
      navigationScrollTop,
      projectPendingId,
      saveEntryDraft,
      takeEntryDraft
    }
  },
  {
    persist: {
      key: 'chat-ui-store',
      storage: typeof localStorage === 'undefined' ? undefined : localStorage,
      pick: ['sidebarCollapsed', 'navigationByUser'],
      debug: true
    }
  }
)
