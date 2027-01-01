/** 模拟本人资料响应。部门与角色改变不应中断当前登录。 */
export async function refreshProfile(server, user, changes) {
  const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')
  const load = authApi.getCurrentUser
  authApi.getCurrentUser = async () => ({
    id: user.userId,
    uid: user.uid,
    username: user.username,
    role: user.userRole,
    department_id: user.departmentId,
    ...changes
  })
  try {
    return await user.getCurrentUser()
  } finally {
    authApi.getCurrentUser = load
  }
}
