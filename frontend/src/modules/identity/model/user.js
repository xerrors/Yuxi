import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { authApi } from '@/apis/auth_api'
import { configureApiAuth } from '@/apis/auth_context'
import { createLoginLifecycle } from './loginSession'

export const useUserStore = defineStore('user', () => {
  // 状态
  const {
    token, userId, userRole, departmentId, accessIdentity, loginSession, sessionRevision,
    setIdentity, onSessionChange, onAccountChange
  } = createLoginLifecycle(globalThis.localStorage?.getItem('user_token') || '')
  const username = ref('')
  const uid = ref('')
  const phoneNumber = ref('')
  const avatar = ref('')
  const departmentName = ref('')

  // 计算属性
  const isLoggedIn = computed(() => loginSession.value.authenticated)
  const isEnterpriseAccount = computed(() => uid.value.startsWith('oidc:'))
  // 开户随机后缀用于唯一性；资料与菜单共享同一可读名称。
  const displayName = computed(() =>
    isEnterpriseAccount.value ? username.value.replace(/-[0-9a-f]{12}$/, '') : username.value
  )
  const isAdmin = computed(() => userRole.value === 'admin' || userRole.value === 'superadmin')
  const isSuperAdmin = computed(() => userRole.value === 'superadmin')

  function updateIdentity(data, id, nextToken) {
    username.value = data.username ?? ''
    uid.value = data.uid ?? ''
    phoneNumber.value = data.phone_number || ''
    avatar.value = data.avatar || ''
    departmentName.value = data.department_name || ''
    setIdentity({ id, role: data.role ?? '', department: data.department_id || null, nextToken })
  }

  /** 统一应用认证响应，保持响应式会话与持久 token 同步。 */
  function applySession(data) {
    localStorage.setItem('user_token', data.access_token)
    updateIdentity(data, data.user_id ?? data.uid ?? null, data.access_token)
  }

  /** 登录和首次初始化共用身份交接。等待期间发生退出或换号就放弃跳转。 */
  async function authenticate(request, credentials) {
    const session = loginSession.value
    const applied = await session.run(() => request(credentials, session.signal), (data) => {
      applySession(data)
      return true
    })
    return Boolean(applied)
  }
  const login = (credentials) => authenticate(authApi.login, credentials)
  const initialize = (admin) => authenticate(authApi.initialize, admin)

  /** 结束本页登录。另一个标签页已写入新凭据时保留它。 */
  function logout() {
    const previousToken = token.value
    updateIdentity({}, null, '')
    if (localStorage.getItem('user_token') === previousToken) localStorage.removeItem('user_token')
  }

  function expireOrThrow(error) {
    if (error.status !== 401) throw error
    logout()
  }

  /** 主动退出要等服务端确认。旧登录的回执不能让当前用户跳回登录页。 */
  async function requestLogout() {
    await loginSession.value.run(() => authApi.logout(), logout, expireOrThrow)
    return !isLoggedIn.value
  }

  async function checkFirstRun() {
    try {
      const data = await authApi.checkFirstRun()
      return data.first_run
    } catch (error) {
      console.error('检查首次运行状态错误:', error)
      return false
    }
  }

  // 用于API请求的授权头
  function getAuthHeaders() {
    return {
      Authorization: `Bearer ${token.value}`
    }
  }

  async function createUser(userData) {
    try {
      return await authApi.createUser(userData)
    } catch (error) {
      console.error('创建用户错误:', error)
      throw error
    }
  }

  async function updateUser(userId, userData) {
    try {
      return await authApi.updateUser(userId, userData)
    } catch (error) {
      console.error('更新用户错误:', error)
      throw error
    }
  }

  async function deleteUser(userId) {
    try {
      return await authApi.deleteUser(userId)
    } catch (error) {
      console.error('删除用户错误:', error)
      throw error
    }
  }

  // 验证用户名并生成uid
  async function validateUsernameAndGenerateUid(username) {
    try {
      return await authApi.validateUsername(username)
    } catch (error) {
      console.error('用户名验证错误:', error)
      throw error
    }
  }

  /** 写入回执仍交给调用方，只允许发起者更新页面资料。 */
  async function uploadAvatar(file) {
    const publish = loginSession.value.guard((data) => { avatar.value = data.avatar_url })
    const data = await authApi.uploadAvatar(file)
    publish(data)
    return data
  }

  function getCurrentUser() {
    return loginSession.value.run(() => authApi.getCurrentUser(), (userData) => {
      updateIdentity(userData, userData.id)
      return userData
    })
  }

  /** 有凭据而账号信息未加载时恢复身份。临时失败由路由保留重试入口。 */
  function restoreSession() {
    if (!isLoggedIn.value || userId.value) return
    return getCurrentUser().catch(loginSession.value.guard(expireOrThrow))
  }

  async function updateProfile(profileData) {
    const publish = loginSession.value.guard((data) => {
      if (typeof data.username === 'string') username.value = data.username
      if (typeof data.phone_number !== 'undefined') phoneNumber.value = data.phone_number || ''
    })
    const data = await authApi.updateProfile(profileData)
    publish(data)
    return data
  }

  return {
    // 状态
    token,
    loginSession,
    sessionRevision,
    userId,
    username,
    uid,
    phoneNumber,
    avatar,
    userRole,
    departmentId,
    departmentName,

    // 计算属性
    isLoggedIn,
    accessIdentity,
    isEnterpriseAccount,
    displayName,
    isAdmin,
    isSuperAdmin,

    // 方法
    applySession,
    onSessionChange,
    onAccountChange,
    login,
    logout,
    requestLogout,
    restoreSession,
    initialize,
    checkFirstRun,
    getAuthHeaders,
    createUser,
    updateUser,
    deleteUser,
    validateUsernameAndGenerateUid,
    uploadAvatar,
    getCurrentUser,
    updateProfile
  }
})

configureApiAuth({
  getToken: () => useUserStore().token,
  getSessionSignal: () => useUserStore().loginSession.signal,
  isAdmin: () => useUserStore().isAdmin,
  isSuperAdmin: () => useUserStore().isSuperAdmin,
  onUnauthorized: () => {
    const userStore = useUserStore()
    if (userStore.isLoggedIn) userStore.logout()
  }
})

// 检查当前用户是否有超级管理员权限
export const checkSuperAdminPermission = () => {
  const userStore = useUserStore()
  return userStore.isSuperAdmin
}
