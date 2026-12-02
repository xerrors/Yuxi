/** 在路由启动前清除演示凭据，取出账号和密码作为表单初值。 */
export function readDemoLoginLink(browser) {
  const { location, history } = browser
  if (location.pathname !== '/auth/local-link') return null
  const params = new URLSearchParams(location.hash.slice(1))

  history.replaceState(history.state, '', '/login')
  const loginId = params.get('account') || ''
  const password = params.get('password') || ''
  return loginId || password ? { loginId, password } : null
}
