import { computed, onScopeDispose, shallowRef, watch } from 'vue'

/** 一次登录持有一个信号。同一用户拿到相同凭据也不能接手上次登录的回执。 */
function createSession(revision, signal, authenticated) {
  /** 将回调绑定到本次登录，适用于队列、视图释放和提交后的收尾。 */
  function guard(callback) {
    return (...args) => {
      if (!signal.aborted) return callback(...args)
    }
  }

  /** 延迟执行的操作和回执都归发起者。中止等待不代表服务器撤回了写入。 */
  async function run(request, success, failure) {
    if (signal.aborted) return
    try {
      const result = await request()
      if (signal.aborted) return
      return success ? await success(result) : result
    } catch (error) {
      if (signal.aborted) return
      if (failure) return failure(error)
      throw error
    }
  }

  return Object.freeze({ revision, signal, authenticated, guard, run })
}

/** 统一发布登录、退出和身份替换。启动时补齐已有凭据的账号信息属于同一次登录。 */
export function createLoginLifecycle(initialToken) {
  let controller = new AbortController()
  const current = shallowRef({
    userId: null,
    session: createSession(0, controller.signal, Boolean(initialToken)),
    access: Object.freeze({ token: initialToken, sessionRevision: 0, role: '', departmentId: null })
  })
  const loginSession = computed(() => current.value.session)
  const accessIdentity = computed(() => current.value.access)

  /** 角色、部门和凭据一起替换。补齐账号但权限未变时保留目录和成员选择。 */
  function setIdentity({ id, role, department: departmentId, nextToken }) {
    const previous = current.value
    let { session, access } = previous
    const token = nextToken === undefined ? access.token : nextToken
    if (nextToken !== undefined || (previous.userId != null && previous.userId !== id)) {
      controller.abort()
      controller = new AbortController()
      session = createSession(session.revision + 1, controller.signal, Boolean(token))
    }
    if (session !== previous.session || role !== access.role || departmentId !== access.departmentId) {
      access = Object.freeze({ token, sessionRevision: session.revision, role, departmentId })
    }
    current.value = { userId: id, session, access }
  }

  onScopeDispose(() => controller.abort())

  /** 保活视图和共享缓存同步释放，订阅随所在组件或 Store 一起销毁。 */
  function onSessionChange(reset) {
    return watch(loginSession, reset, { flush: 'sync' })
  }

  /** 本地数据以账号为准。已有凭据首次确认账号时也要读取，不能打断登录中的请求。 */
  function onAccountChange(restore) {
    const owner = () => loginSession.value.authenticated ? current.value.userId : null
    return watch([loginSession, owner], ([, id]) => restore(id), {
      flush: 'sync',
      immediate: true
    })
  }

  return {
    token: computed(() => accessIdentity.value.token),
    userId: computed(() => current.value.userId),
    userRole: computed(() => accessIdentity.value.role),
    departmentId: computed(() => accessIdentity.value.departmentId),
    sessionRevision: computed(() => loginSession.value.revision),
    loginSession, accessIdentity, setIdentity, onSessionChange, onAccountChange
  }
}

/** 跨标签更换账号时只退出本页。 */
export function observeBrowserLogin(user, onExternalLogout) {
  function reconcile(event) {
    if (event.type === 'storage' && event.key !== null && event.key !== 'user_token') return
    if (event.type === 'pageshow' && !event.persisted) return
    const stored = localStorage.getItem('user_token') || ''
    if (stored === user.token) return
    user.logout()
    onExternalLogout()
  }
  window.addEventListener('storage', reconcile)
  window.addEventListener('pageshow', reconcile)
  onScopeDispose(() => {
    window.removeEventListener('storage', reconcile)
    window.removeEventListener('pageshow', reconcile)
  })
}
