export const roleFilterOptions = [
  { label: '超级管理员', value: 'superadmin' },
  { label: '管理员', value: 'admin' },
  { label: '普通用户', value: 'user' }
]

/** 个人资料使用未知角色提示，管理列表保留未识别的角色代码。 */
export function getRoleDisplayName(role, fallback = '未知角色') {
  return roleFilterOptions.find((option) => option.value === role)?.label ?? fallback
}
