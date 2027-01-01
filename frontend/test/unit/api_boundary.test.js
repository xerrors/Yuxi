import assert from 'node:assert/strict'
import test from 'node:test'

import { createPinia, setActivePinia } from 'pinia'
import { watch } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

const storageValues = new Map()
globalThis.localStorage = {
  getItem: (key) => storageValues.get(key) ?? null,
  setItem: (key, value) => storageValues.set(key, String(value)),
  removeItem: (key) => storageValues.delete(key),
  clear: () => storageValues.clear()
}

async function withServer(run) {
  const server = await createTestServer({
    server: { middlewareMode: true },
    appType: 'custom',
    ssr: { noExternal: ['ant-design-vue'] },
    plugins: [
      {
        name: 'test-message-api',
        enforce: 'pre',
        resolveId(id) {
          return id === 'ant-design-vue' ? '\0test-message-api' : null
        },
        load(id) {
          if (id !== '\0test-message-api') return null
          return `export const message = {
            error(value) { globalThis.__apiBoundaryMessages.push(value) }
          }`
        }
      }
    ]
  })

  try {
    await run(server)
  } finally {
    await server.close()
  }
}

test('公开登录 401 保留服务端错误且不清理当前会话', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'existing-token')
    globalThis.__apiBoundaryMessages = []
    globalThis.window = { location: { href: '/current' } }
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: '用户名或密码错误' }), {
        status: 401,
        headers: { 'content-type': 'application/json' }
      })

    const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')

    await assert.rejects(
      authApi.login({ loginId: 'someone', password: 'wrong' }),
      (error) => error.message === '用户名或密码错误' && error.status === 401
    )
    assert.equal(storageValues.get('user_token'), 'existing-token')
    assert.equal(window.location.href, '/current')
    assert.deepEqual(globalThis.__apiBoundaryMessages, [])
  })
})

test('公开登录与其他 403 区分处理，均不泄漏账户信息', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'fixture-token')
    globalThis.__apiBoundaryMessages = []
    globalThis.fetch = async () => new Response(JSON.stringify({ detail: 'private account data' }), {
      status: 403, headers: { 'content-type': 'application/json' }
    })
    const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')
    const { apiGet } = await server.ssrLoadModule('/src/apis/base.js')
    let loginMessage
    await assert.rejects(authApi.login({ loginId: 'fixture', password: 'wrong' }), (error) => {
      assert.equal(error.status, 403)
      assert.doesNotMatch(error.message, /private account data/)
      loginMessage = error.message
      return true
    })
    for (const [path, authenticated] of [['/api/users', true], ['/api/other-public', false], ['/api/auth/token', true]]) {
      await assert.rejects(apiGet(path, {}, authenticated), (error) => {
        assert.equal(error.status, 403)
        assert.notEqual(error.message, loginMessage)
        assert.doesNotMatch(error.message, /private account data/)
        assert.deepEqual(error.response.data, { detail: error.message })
        return true
      })
    }
    assert.deepEqual(globalThis.__apiBoundaryMessages, [])
  })
})

test('创建有 ZIP 使用 multipart，其余保持 JSON，均只发送一次请求', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'fixture-token')
    const requests = []
    globalThis.fetch = async (url, options) => {
      requests.push({ url, options })
      return new Response(JSON.stringify({ agent: { agent_id: 'created' } }), { headers: { 'content-type': 'application/json' } })
    }
    const { agentApi } = await server.ssrLoadModule('/src/apis/agent_api.js')
    const payload = { name: 'Create', mcp_servers: [] }
    await agentApi.createAgent(payload)
    const file = new File(['zip'], 'guide.zip', { type: 'application/zip' })
    await agentApi.createAgent(payload, file)
    assert.equal(requests.length, 2)
    assert.equal(requests[0].url, '/api/agent')
    assert.deepEqual(JSON.parse(requests[0].options.body), payload)
    assert.equal(requests[1].url, '/api/agent/with-skill')
    assert.equal(requests[1].options.headers['Content-Type'], undefined)
    assert.deepEqual(JSON.parse(requests[1].options.body.get('agent')), payload)
    assert.equal(await requests[1].options.body.get('file').text(), 'zip')
  })
})

test('创建业务错误显示可修正的原因，校验错误继续脱敏', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'fixture-token')
    globalThis.fetch = async () => new Response(JSON.stringify({ detail: { code: 'agent_creation_invalid', message: '无效 ZIP 文件' } }), { status: 422, headers: { 'content-type': 'application/json' } })
    const { agentApi } = await server.ssrLoadModule('/src/apis/agent_api.js')
    await assert.rejects(agentApi.createAgent({ name: 'Create' }, new File(['bad'], 'bad.zip')), (error) => error.status === 422 && error.message === '无效 ZIP 文件')
  })
})

test('登录 423 保留锁定状态、文案和剩余时间响应头', async () => {
  await withServer(async (server) => {
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: '账户已锁定 60 秒' }), {
        status: 423,
        headers: {
          'content-type': 'application/json',
          'X-Lock-Remaining': '60'
        }
      })

    const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')

    await assert.rejects(authApi.login({ loginId: 'someone', password: 'wrong' }), (error) => {
      assert.equal(error.message, '账户已锁定 60 秒')
      assert.equal(error.status, 423)
      assert.equal(error.headers.get('X-Lock-Remaining'), '60')
      return true
    })
  })
})

test('受保护请求的 401 才清理会话并跳转登录页', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'expired-token')
    globalThis.__apiBoundaryMessages = []
    globalThis.window = { location: { href: '/agent' } }
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: '令牌已过期' }), {
        status: 401,
        headers: { 'content-type': 'application/json' }
      })

    const originalSetTimeout = globalThis.setTimeout
    try {
      setActivePinia(createPinia())
      const { apiGet } = await server.ssrLoadModule('/src/apis/base.js')
      const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
      const userStore = useUserStore()
      globalThis.setTimeout = (callback) => {
        callback()
        return 0
      }

      await assert.rejects(apiGet('/api/protected'), (error) => error.status === 401)
      assert.equal(userStore.isLoggedIn, false)
      assert.equal(storageValues.has('user_token'), false)
      assert.equal(window.location.href, '/login')
      assert.equal(globalThis.__apiBoundaryMessages.length, 1)
    } finally {
      globalThis.setTimeout = originalSetTimeout
    }
  })
})

test('换号与退出只发布完整身份，新凭据不能短暂继承原账号的角色或部门', async () => {
  await withServer(async (server) => {
    storageValues.clear()
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    const user = useUserStore(createPinia())
    user.applySession({ access_token: 'first', user_id: 1, role: 'admin', department_id: 3 })
    const permissions = []
    const accounts = []
    const stop = watch(() => user.accessIdentity, (identity) => permissions.push(identity), { flush: 'sync' })
    const unsubscribe = user.onSessionChange(() => accounts.push([user.userId, user.userRole, user.departmentId]))
    try {
      user.applySession({ access_token: 'second', user_id: 2, role: 'user', department_id: 4 })
      assert.throws(() => { user.accessIdentity.role = 'admin' }, TypeError)
      assert.equal(user.isAdmin, false)
      user.logout()
      assert.deepEqual(permissions, [
        { token: 'second', sessionRevision: 2, role: 'user', departmentId: 4 },
        { token: '', sessionRevision: 3, role: '', departmentId: null }
      ])
      assert.deepEqual(accounts, [[2, 'user', 4], [null, '', null]])
    } finally {
      stop()
      unsubscribe()
    }
  })
})

test('登录响应迟到不能覆盖新身份，首页公开请求不受影响', async (t) => {
  await withServer(async (server) => {
    storageValues.clear()
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    const { apiGet } = await server.ssrLoadModule('/src/apis/base.js')
    const user = useUserStore(createPinia())
    const response = Promise.withResolvers()
    const calls = []
    t.mock.method(globalThis, 'fetch', (url, { signal }) => {
      calls.push({ url, signal })
      return url === '/api/auth/token' ? response.promise : Response.json({ status: 'ok' })
    })
    const login = user.login({ loginId: 'first', password: 'fixture' })
    const health = apiGet('/api/health', {}, false)
    user.applySession({ access_token: 'second', user_id: 2, role: 'user' })
    response.resolve(Response.json({ access_token: 'first', user_id: 1, role: 'user' }))
    assert.equal(await login, false)
    assert.equal(user.userId, 2)
    assert.equal(storageValues.get('user_token'), 'second')
    assert.equal(calls[0].signal.aborted, true)
    assert.equal(calls[1].signal, undefined)
    assert.deepEqual(await health, { status: 'ok' })
  })
})

test('旧会话的资料更新与头像响应不改写新账号', async (t) => {
  await withServer(async (server) => {
    storageValues.clear()
    const pending = []
    t.mock.method(globalThis, 'fetch', (url, { headers }) =>
      new Promise((resolve) => pending.push({ url, authorization: headers.Authorization, resolve }))
    )
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    setActivePinia(createPinia())
    const user = useUserStore()
    user.applySession({ access_token: 'prior-profile', user_id: 1, uid: 'first', role: 'user' })
    const profile = user.updateProfile({ username: 'First', phone_number: 'old-phone' })
    const avatar = user.uploadAvatar(new File(['avatar'], 'old.png', { type: 'image/png' }))
    assert.deepEqual(pending.map(({ url, authorization }) => [url, authorization]), [
      ['/api/auth/profile', 'Bearer prior-profile'],
      ['/api/auth/upload-avatar', 'Bearer prior-profile']
    ])

    user.applySession({
      access_token: 'current-profile', user_id: 2, uid: 'second', role: 'user',
      username: 'Second', phone_number: 'current-phone', avatar: '/current.png'
    })
    const profileResponse = { username: 'First', phone_number: 'old-phone' }
    const avatarResponse = { avatar_url: '/old.png' }
    pending[0].resolve(Response.json(profileResponse))
    pending[1].resolve(Response.json(avatarResponse))
    assert.deepEqual(await Promise.all([profile, avatar]), [profileResponse, avatarResponse])
    assert.deepEqual([user.username, user.phoneNumber, user.avatar], ['Second', 'current-phone', '/current.png'])
  })
})

test('退出失败保留原登录，重新登录后旧退出回执不能清除本次身份', async (t) => {
  await withServer(async (server) => {
    storageValues.clear()
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    const user = useUserStore(createPinia())
    const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')
    const login = () => user.applySession({ access_token: 'same-token', user_id: 1, role: 'user' })
    login()
    t.mock.method(authApi, 'logout', async () => { throw Object.assign(new Error(), { status: 503 }) })
    await assert.rejects(user.requestLogout(), { status: 503 })
    assert.equal(user.isLoggedIn, true)
    const response = Promise.withResolvers()
    t.mock.method(authApi, 'logout', () => response.promise)
    const ending = user.requestLogout()
    login()
    response.resolve({})
    assert.equal(await ending, false)
    assert.equal(storageValues.get('user_token'), 'same-token')
    assert.equal(await user.requestLogout(), true)
    assert.equal(user.isLoggedIn, false)
    assert.equal(storageValues.has('user_token'), false)
  })
})

test('旧会话的 401 不影响替换后的凭据，重复 401 只通知一次', async (t) => {
  await withServer(async (server) => {
    storageValues.clear()
    globalThis.__apiBoundaryMessages = []
    globalThis.window = { location: { href: '/agent' } }
    const pending = []
    t.mock.method(globalThis, 'fetch', (_url, options) =>
      new Promise((resolve) => pending.push({ resolve, signal: options.signal, authorization: options.headers.Authorization }))
    )

    const { apiGet } = await server.ssrLoadModule('/src/apis/base.js')
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    setActivePinia(createPinia())
    const userStore = useUserStore()
    const applySession = (token, id) =>
      userStore.applySession({ access_token: token, user_id: id, uid: String(id), role: 'user' })
    const timers = []
    const setTimeout = globalThis.setTimeout
    t.mock.method(globalThis, 'setTimeout', (callback, delay, ...args) => {
      if (delay !== 1500) return setTimeout(callback, delay, ...args)
      timers.push(callback)
    })
    const reject = async (index, promise) => {
      pending[index].resolve(Response.json({ detail: '令牌已失效' }, { status: 401 }))
      await assert.rejects(promise, { status: 401 })
    }

    applySession('old-token', 1)
    const oldRequest = apiGet('/api/old-request')
    assert.equal(pending[0].authorization, 'Bearer old-token')
    applySession('replacement-token', 2)
    await reject(0, oldRequest)
    assert.equal(userStore.userId, 2)
    assert.equal(storageValues.get('user_token'), 'replacement-token')
    assert.deepEqual(globalThis.__apiBoundaryMessages, [])
    assert.equal(timers.length, 0)

    const currentRequest = apiGet('/api/current-request')
    const duplicate = apiGet('/api/duplicate')
    assert.equal(pending[1].authorization, 'Bearer replacement-token')
    await reject(1, currentRequest)
    await reject(2, duplicate)
    assert.equal(storageValues.has('user_token'), false)
    assert.equal(globalThis.__apiBoundaryMessages.length, 1)
    assert.equal(timers.length, 1)

    applySession('new-token', 3)
    timers[0]()
    assert.equal(window.location.href, '/agent')
    assert.equal(storageValues.get('user_token'), 'new-token')

    const oldTabRequest = apiGet('/api/old-tab')
    storageValues.set('user_token', 'other-tab-token')
    await reject(3, oldTabRequest)
    assert.equal(userStore.isLoggedIn, false)
    assert.equal(storageValues.get('user_token'), 'other-tab-token')
    assert.equal(timers.length, 2)
    window.location = { pathname: '/login', href: '/login?redirect=/agent' }
    timers[1]()
    assert.equal(window.location.href, '/login?redirect=/agent', '登录页已打开时保留当前表单')

    applySession('same-token', 4)
    const retainedView = new AbortController()
    const stale = apiGet('/api/retained-view', { signal: retainedView.signal })
    applySession('same-token', 4)
    await reject(4, stale)
    assert.equal(userStore.userId, 4, '旧请求的 401 不能结束相同账号的新登录')
    assert.equal(pending[4].signal.aborted, true)
    assert.equal(retainedView.signal.aborted, false, '生命周期不能撤销视图拥有的信号')
    assert.equal(timers.length, 2)
  })
})

test('用户 Store 的 422 传播链不泄露认证头、密码或 Pydantic input', async () => {
  await withServer(async (server) => {
    storageValues.clear()
    const secretToken = 'secret-bearer-token'
    const secretPassword = 'secret-password'
    const secretResponse = 'secret-response-context'
    const logged = []
    const originalConsoleError = console.error

    try {
      console.error = (...values) => logged.push(values)
      globalThis.fetch = async () =>
        new Response(
          JSON.stringify({
            detail: [
              {
                loc: ['body', 'password'],
                msg: 'Value error',
                type: 'value_error',
                input: secretPassword,
                ctx: { secret: secretResponse }
              }
            ]
          }),
          {
            status: 422,
            statusText: 'Unprocessable Entity',
            headers: { 'content-type': 'application/json' }
          }
        )

      setActivePinia(createPinia())
      const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
      const userStore = useUserStore()
      userStore.applySession({ access_token: secretToken, user_id: 1 })

      await assert.rejects(
        userStore.createUser({ username: 'new-user', password: secretPassword }),
        (error) => error.status === 422
      )

      const serializedLogs = JSON.stringify(logged)
      assert.equal(serializedLogs.includes(secretToken), false)
      assert.equal(serializedLogs.includes(secretPassword), false)
      assert.equal(serializedLogs.includes(secretResponse), false)
      assert.equal(serializedLogs.includes('/api/auth/users'), true)
      assert.equal(serializedLogs.includes('422'), true)
    } finally {
      console.error = originalConsoleError
    }
  })
})

test('用户 Store 的普通错误传播链不附着或记录服务端任意响应上下文', async () => {
  await withServer(async (server) => {
    storageValues.clear()
    const secretToken = 'secret-bearer-token'
    const secretPassword = 'secret-password'
    const secretResponse = 'secret-response-context'
    const logged = []
    const originalConsoleError = console.error

    try {
      console.error = (...values) => logged.push(values)
      globalThis.fetch = async () =>
        new Response(
          JSON.stringify({
            detail: {
              message: secretResponse,
              context: { note: secretPassword }
            }
          }),
          {
            status: 400,
            statusText: secretResponse,
            headers: { 'content-type': 'application/json' }
          }
        )

      setActivePinia(createPinia())
      const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
      const userStore = useUserStore()
      userStore.applySession({ access_token: secretToken, user_id: 1 })

      await assert.rejects(
        userStore.createUser({ username: 'new-user', password: secretPassword }),
        (error) => {
          assert.equal(error.status, 400)
          assert.doesNotMatch(error.message, /secret-response-context|secret-password/)
          assert.deepEqual(error.response.data, { detail: error.message })
          return true
        }
      )

      const serializedLogs = JSON.stringify(logged)
      assert.equal(serializedLogs.includes(secretToken), false)
      assert.equal(serializedLogs.includes(secretPassword), false)
      assert.equal(serializedLogs.includes(secretResponse), false)
      assert.equal(serializedLogs.includes('/api/auth/users'), true)
      assert.equal(serializedLogs.includes('400'), true)
    } finally {
      console.error = originalConsoleError
    }
  })
})

test('Skill 业务错误展示具体原因且丢弃额外响应字段', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'fixture-token')
    const detail = {
      code: 'skill_request_invalid',
      message: 'SKILL.md frontmatter.slug 必须是小写字母/数字/短横线',
      context: { secret: 'should-drop' }
    }
    globalThis.fetch = async () => new Response(JSON.stringify({ detail }), {
      status: 400, headers: { 'content-type': 'application/json' }
    })
    const { prepareSkillUpload } = await server.ssrLoadModule('/src/apis/skill_api.js')
    const { resolveApiErrorMessage } = await server.ssrLoadModule('/src/apis/base.js')
    await assert.rejects(prepareSkillUpload(new Blob(['invalid skill'])), (error) => {
      assert.equal(error.status, 400)
      assert.equal(resolveApiErrorMessage(error, '解析 Skill 失败'), detail.message)
      assert.deepEqual(error.response.data.detail, { code: detail.code, message: detail.message })
      assert.equal(JSON.stringify(error.response.data).includes('should-drop'), false)
      return true
    })
  })
})

test('知识库 URL 导入保留业务拒绝原因，额外响应字段不进入页面错误', async () => {
  await withServer(async (server) => {
    const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
    configureApiAuth({ getToken: () => 'fixture-token', isAdmin: () => true })
    const { fileApi } = await server.ssrLoadModule('/src/apis/knowledge_api.js')
    const { resolveApiErrorMessage } = await server.ssrLoadModule('/src/apis/base.js')
    const detail = {
      code: 'url_fetch_rejected', message: 'URL 导入未启用，请联系管理员配置域名白名单',
      context: { secret: 'private-url-diagnostic' }
    }
    globalThis.fetch = async () => new Response(JSON.stringify({ detail }), {
      status: 400, headers: { 'content-type': 'application/json' }
    })
    await assert.rejects(fileApi.fetchUrl('https://example.test/page'), (error) => {
      assert.equal(error.status, 400)
      assert.equal(resolveApiErrorMessage(error), detail.message)
      assert.deepEqual(error.response.data.detail, { code: detail.code, message: detail.message })
      assert.equal(JSON.stringify(error).includes('private-url-diagnostic'), false)
      return true
    })
  })
})

test('连接器 HTTP 策略拒绝保留明确提示，创建与编辑一致', async () => {
  await withServer(async (server) => {
    const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
    configureApiAuth({ getToken: () => 'fixture-token', isAdmin: () => true })
    const { mcpApi } = await server.ssrLoadModule('/src/apis/mcp_api.js')
    const detail = {
      code: 'mcp_https_required', message: '连接器认证要求 HTTPS；隔离开发环境可显式开启 MCP_ALLOW_INSECURE_HTTP',
      context: { secret: 'private-mcp-diagnostic' }
    }
    globalThis.fetch = async () => new Response(JSON.stringify({ detail }), {
      status: 400, headers: { 'content-type': 'application/json' }
    })
    for (const request of [() => mcpApi.createMcpServer({}), () => mcpApi.updateMcpServer('fixture', {})]) {
      await assert.rejects(request, (error) => {
        assert.equal(error.status, 400)
        assert.equal(error.message, detail.message)
        assert.deepEqual(error.response.data.detail, { code: detail.code, message: detail.message })
        assert.equal(JSON.stringify(error).includes('private-mcp-diagnostic'), false)
        return true
      })
    }
  })
})

test('错误文案解析保留脱敏字符串、冲突提示和默认文案', async () => {
  await withServer(async (server) => {
    const { resolveApiErrorMessage } = await server.ssrLoadModule('/src/apis/base.js')
    assert.equal(resolveApiErrorMessage({ response: { data: { detail: '请求参数错误' } } }), '请求参数错误')
    assert.equal(resolveApiErrorMessage(new Error('请求冲突，请刷新后重试')), '请求冲突，请刷新后重试')
    assert.equal(resolveApiErrorMessage({}, '解析 Skill 失败'), '解析 Skill 失败')
  })
})

test('409 冲突优先展示后端业务文案而不是刷新兜底', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'fixture-token')
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: 'Thread 已归档' }), {
        status: 409,
        headers: { 'content-type': 'application/json' }
      })
    const { apiRequest } = await server.ssrLoadModule('/src/apis/base.js')
    await assert.rejects(apiRequest('/api/v1/agents/sessions/x/events', { method: 'POST' }), (error) => {
      assert.equal(error.status, 409)
      assert.equal(error.message, 'Thread 已归档')
      return true
    })
  })
})

test('用户管理分页 API 只请求当前页并编码服务端筛选条件', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'test-token')
    const requests = []
    globalThis.fetch = async (url) => {
      requests.push(String(url))
      return new Response(JSON.stringify({ items: [], total: 0, limit: 20, offset: 40 }), {
        status: 200,
        headers: { 'content-type': 'application/json' }
      })
    }

    setActivePinia(createPinia())
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    useUserStore().applySession({ access_token: 'test-token', role: 'superadmin' })
    const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')

    const page = await authApi.getUsersPage({
      offset: 40,
      limit: 20,
      search: '张 三',
      departmentId: 3,
      role: 'admin'
    })

    assert.deepEqual(requests, [
      '/api/auth/users/page?offset=40&limit=20&search=%E5%BC%A0+%E4%B8%89&department_id=3&role=admin&user_kind=human'
    ])
    assert.equal(page.total, 0)
    await authApi.getUsersPage({ userKind: 'all' })
    assert.equal(requests.at(-1), '/api/auth/users/page?offset=0&limit=50&user_kind=all')
  })
})

test('知识库 API 单一构造并编码文件上传端点', async () => {
  await withServer(async (server) => {
    const { fileApi } = await server.ssrLoadModule('/src/apis/knowledge_api.js')

    assert.equal(fileApi.getUploadUrl(), '/api/knowledge/files/upload')
    assert.equal(
      fileApi.getUploadUrl('kb/with space'),
      '/api/knowledge/files/upload?kb_id=kb%2Fwith%20space'
    )
  })
})

test('共享查询参数边界保留 false/0 并省略 undefined/null/空字符串', async () => {
  await withServer(async (server) => {
    const { buildQuery } = await server.ssrLoadModule('/src/apis/base.js')

    assert.equal(
      buildQuery({
        false_value: false,
        zero_value: 0,
        empty_value: '',
        null_value: null,
        undefined_value: undefined,
        text: 'a b/c'
      }),
      'false_value=false&zero_value=0&text=a+b%2Fc'
    )
  })
})

test('四个 API 模块复用查询参数边界并保持 endpoint 问号语义', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'test-token')
    const requests = []
    globalThis.fetch = async (url) => {
      requests.push(String(url))
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { 'content-type': 'application/json' }
      })
    }

    setActivePinia(createPinia())
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    useUserStore().applySession({ access_token: 'test-token', role: 'admin' })
    const { projectApi } = await server.ssrLoadModule('/src/apis/project_api.js')
    const { searchViewerFiles } = await server.ssrLoadModule('/src/apis/viewer_filesystem.js')
    const { getWorkspaceKnowledgeTree } = await server.ssrLoadModule('/src/apis/workspace_api.js')
    const { documentApi } = await server.ssrLoadModule('/src/apis/knowledge_api.js')

    await projectApi.getHistoryCandidates({ query: '', limit: 0, offset: 0 })
    await searchViewerFiles('thread-1', '')
    await getWorkspaceKnowledgeTree('kb-1', {
      page: 0,
      pageSize: false,
      recursive: false,
      filesOnly: false
    })
    await documentApi.listDocuments('kb-1', {
      page: 0,
      page_size: false,
      empty: '',
      ignored: null
    })
    await documentApi.listDocuments('kb-1')

    assert.deepEqual(requests, [
      '/api/projects/history-candidates?limit=0&offset=0',
      '/api/viewer/filesystem/search?thread_id=thread-1',
      '/api/workspace/knowledge/tree?kb_id=kb-1&page=0&page_size=false&recursive=false&files_only=false',
      '/api/knowledge/knowledge-bases/kb-1/documents?page=0&page_size=false',
      '/api/knowledge/knowledge-bases/kb-1/documents'
    ])
  })
})

test('个人空间文件夹上传发送根目录和逐文件相对路径，普通上传保留原协议', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'test-token')
    const requests = []
    globalThis.fetch = async (url, options) => {
      requests.push({ url, options })
      return new Response(JSON.stringify({ success: true }), {
        headers: { 'content-type': 'application/json' }
      })
    }
    const { uploadWorkspaceFiles } = await server.ssrLoadModule('/src/apis/workspace_api.js')
    const files = [new File(['alpha'], 'same.txt'), new File(['beta'], 'same.txt')]
    const paths = [' 根目录/甲/same.txt', ' 根目录/乙/same.txt']

    await uploadWorkspaceFiles('/目标目录', files, paths)
    await uploadWorkspaceFiles('/目标目录', files.slice(0, 1))

    assert.equal(requests[0].url, '/api/workspace/upload')
    assert.equal(requests[0].options.body.get('parent_path'), '/目标目录')
    assert.deepEqual(requests[0].options.body.getAll('relative_paths'), paths)
    const sent = requests[0].options.body.getAll('files')
    assert.deepEqual(sent.map((file) => file.name), ['same.txt', 'same.txt'])
    assert.deepEqual(await Promise.all(sent.map((file) => file.text())), ['alpha', 'beta'])
    assert.equal(requests[1].options.body.has('relative_paths'), false)
  })
})

test('Project 与 Workspace API 按 xhome 契约构造请求', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'test-token')
    const requests = []
    globalThis.fetch = async (url, options = {}) => {
      requests.push({ url, options })
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { 'content-type': 'application/json' }
      })
    }

    setActivePinia(createPinia())
    const { projectApi } = await server.ssrLoadModule('/src/apis/project_api.js')
    const { createWorkspaceDirectory, getWorkspaceTree } = await server.ssrLoadModule(
      '/src/apis/workspace_api.js'
    )

    await projectApi.getProjects()
    await projectApi.createProject({
      requestId: 'request-1',
      name: '客户交付',
      mode: 'linked',
      path: '/clients/acme'
    })
    await projectApi.getHistoryCandidates({ query: '交付', limit: 10, offset: 20 })
    await getWorkspaceTree('/projects')
    await getWorkspaceTree('/projects', true, true)
    await createWorkspaceDirectory('/projects', '客户交付')

    assert.equal(requests[0].url, '/api/projects')
    assert.deepEqual(JSON.parse(requests[1].options.body), {
      request_id: 'request-1',
      name: '客户交付',
      workdir: { mode: 'linked', path: 'clients/acme' }
    })
    assert.equal(
      requests[2].url,
      '/api/projects/history-candidates?q=%E4%BA%A4%E4%BB%98&limit=10&offset=20'
    )
    assert.equal(
      requests[3].url,
      '/api/workspace/tree?path=%2Fprojects&recursive=false&files_only=false'
    )
    assert.equal(
      requests[4].url,
      '/api/workspace/tree?path=%2Fprojects&recursive=true&files_only=true'
    )
    assert.deepEqual(JSON.parse(requests[5].options.body), {
      parent_path: '/projects',
      name: '客户交付'
    })
  })
})

test('工具元数据 API 使用普通用户认证且普通用户可正常请求', async () => {
  await withServer(async (server) => {
    storageValues.clear()
    storageValues.set('user_token', 'user-token')
    globalThis.fetch = async (url) => {
      assert.equal(url, '/api/system/tools')
      return new Response(
        JSON.stringify({ success: true, data: [{ name: '搜索', slug: 'web_search' }] }),
        {
          status: 200,
          headers: { 'content-type': 'application/json' }
        }
      )
    }

    setActivePinia(createPinia())
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    const userStore = useUserStore()
    userStore.applySession({ access_token: 'user-token' })
    userStore.role = 'user' // 非管理员

    const { toolApi } = await server.ssrLoadModule('/src/apis/tool_api.js')
    const result = await toolApi.getTools()
    assert.equal(result.success, true)
    assert.equal(result.data.length, 1)
    assert.equal(result.data[0].slug, 'web_search')
  })
})

test('服务端 5xx 文案不泄露部署命令且保留错误状态', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'test-token')
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: 'internal details' }), {
        status: 500,
        headers: { 'content-type': 'application/json' }
      })

    setActivePinia(createPinia())
    const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
    useUserStore().applySession({ access_token: 'test-token' })
    const { apiGet } = await server.ssrLoadModule('/src/apis/base.js')

    await assert.rejects(apiGet('/api/failing'), (error) => {
      assert.equal(error.status, 500)
      assert.doesNotMatch(error.message, /internal details|docker compose/i)
      return true
    })
  })
})

test('只有带验证标识的原始 GET 可以直接读取 304', async () => {
  await withServer(async (server) => {
    const { apiRequest } = await server.ssrLoadModule('/src/apis/base.js')
    const conditional = { 'If-None-Match': '"page"' }
    globalThis.fetch = async () => new Response(null, { status: 304 })
    for (const [method, headers, responseType] of [
      ['GET', {}, 'response'],
      ['POST', conditional, 'response'],
      ['GET', conditional, 'json']
    ]) {
      await assert.rejects(
        apiRequest('/api/v1/agents/sessions', { method, headers }, false, responseType),
        error => error.status === 304
      )
    }
    const validated = await apiRequest('/api/v1/agents/sessions', { method: 'GET', headers: conditional }, false, 'response')
    assert.equal(validated.status, 304)
  })
})

test('Skill 详情通过实际 skillApi 对象读取隐藏的单个绑定资源', async () => {
  await withServer(async (server) => {
    globalThis.__apiBoundaryMessages = []
    let requestedPath
    globalThis.fetch = async (path) => {
      requestedPath = path
      return new Response(
        JSON.stringify({ data: { slug: 'agent-bound-fixture', bound_agent_id: 1 } }),
        {
          status: 200,
          headers: { 'content-type': 'application/json' }
        }
      )
    }
    const { skillApi } = await server.ssrLoadModule('/src/apis/skill_api.js')
    const detail = await skillApi.getSkillDetail('agent-bound-fixture')
    assert.equal(requestedPath, '/api/system/skills/agent-bound-fixture')
    assert.equal(detail.data.bound_agent_id, 1)
  })
})

test('共享权限候选查询把 search/roles/include_uids 下推为查询串，空参数不带', async () => {
  await withServer(async (server) => {
    storageValues.set('user_token', 'fixture-token')
    const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
    configureApiAuth({ getToken: () => 'fixture-token', isAdmin: () => true })
    const requests = []
    globalThis.fetch = async (url) => {
      requests.push(String(url))
      return new Response(JSON.stringify([]), { headers: { 'content-type': 'application/json' } })
    }
    const { authApi } = await server.ssrLoadModule('/src/apis/auth_api.js')
    await authApi.getUserAccessOptions({ search: ' zhang ', includeUids: ['u1', 'u2'], roles: ['admin', 'superadmin'], limit: 50 })
    const pushed = decodeURIComponent(requests[0])
    assert.match(pushed, /search=zhang/)
    assert.match(pushed, /include_uids=u1,u2/)
    assert.match(pushed, /roles=admin,superadmin/)
    await authApi.getUserAccessOptions({ includeUids: ['u2'], limit: 0 })
    const selectedQuery = new URL(requests[1], 'https://example.test').searchParams
    assert.deepEqual(Array.from(selectedQuery), [['include_uids', 'u2'], ['limit', '0']])
    await authApi.getUserAccessOptions()
    assert.equal(requests[2], '/api/auth/users/access-options')
  })
})
