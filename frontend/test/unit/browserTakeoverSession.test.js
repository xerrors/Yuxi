import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createTestServer } from '../helpers/createTestServer.js'

const targetA = { turnId: 'turn-a', waitpointId: 'wait-a' }
const targetB = { turnId: 'turn-b', waitpointId: 'wait-b' }
const keyA = 'browser-takeover:turn-a:wait-a'
const keyB = 'browser-takeover:turn-b:wait-b'
const tokenA = 'a'.repeat(64)
const tokenB = 'b'.repeat(64)
const lease = { instance_id: 'instance-a', connection_id: 'connection-a' }

/** 加载真实会话模块及 HTTP 适配层，仅替换浏览器存储和服务端响应。 */
async function setup(t, initial = []) {
  const values = new Map(initial)
  const storage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key)
  }
  const requests = []
  let respond = () => new Response(null, { status: 204 })
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const request = { url, options, body: JSON.parse(options.body) }
    requests.push(request)
    return respond(request)
  })
  const server = await createTestServer({ server: { middlewareMode: true }, plugins: [{
    name: 'takeover-feedback-boundary', enforce: 'pre',
    resolveId: id => id === 'ant-design-vue' ? '\0takeover-feedback' : null,
    load: id => id === '\0takeover-feedback' ? 'export const message = { error() {} }' : null
  }] })
  t.after(() => server.close())
  const { configureApiAuth } = await server.ssrLoadModule('/src/apis/auth_context.js')
  configureApiAuth({ getToken: () => { throw new Error('接管流程不得读取产品 JWT') } })
  const { createBrowserTakeoverSession } = await server.ssrLoadModule('/src/modules/session/model/browserTakeoverSession.js')
  return {
    values, storage, requests,
    create: () => createBrowserTakeoverSession({ storage }),
    respond: fn => { respond = fn }
  }
}

test('交还 HTTP 响应丢失后从 sessionStorage 恢复，complete 确认后才清除意图', async t => {
  const fixture = await setup(t, [[keyA, `ready:${tokenA}`]])
  const session = fixture.create()
  session.select(targetA)
  const response = Promise.withResolvers()
  fixture.respond(request => {
    assert.equal(request.body.action, 'release')
    assert.equal(fixture.storage.getItem(keyA), `returning:${tokenA}`, '请求发送前必须持久交还意图')
    return response.promise
  })
  const abort = new AbortController()
  const returning = session.state.viewer.controlViewer({ ...lease, action: 'release' }, { signal: abort.signal })
  assert.equal(session.state.phase, 'returning')
  assert.ok(session.state.viewer)
  session.dispose()
  abort.abort()
  assert.equal(fixture.requests[0].options.signal, undefined, '卸载不得 abort release')
  response.reject(new TypeError('服务端已处理，但响应丢失'))
  await assert.rejects(returning)
  assert.equal(fixture.storage.getItem(keyA), `returning:${tokenA}`)

  const confirmation = Promise.withResolvers()
  fixture.respond(() => confirmation.promise)
  const restored = fixture.create()
  const recovering = restored.select(targetA)
  assert.equal(restored.state.phase, 'returning')
  assert.equal(restored.state.busy, true)
  assert.equal(fixture.requests.at(-1).url, '/api/devices/browser-takeover/turn-a/wait-a/complete')
  assert.equal(fixture.requests.at(-1).options.headers.Authorization, `Bearer ${tokenA}`)
  confirmation.resolve(new Response(null, { status: 204 }))
  await recovering
  assert.equal(restored.state.phase, 'finished')
  assert.equal(restored.state.viewer, null)
  assert.equal(fixture.storage.getItem(keyA), null)
})

test('交还已完成但响应丢失时，当前页直接确认完成而不依赖已关闭的观看连接', async t => {
  const fixture = await setup(t, [[keyA, `ready:${tokenA}`]])
  const session = fixture.create()
  session.select(targetA)
  fixture.respond(request => {
    if (request.url.endsWith('/control')) throw new TypeError('交还响应丢失')
    assert.equal(request.url, '/api/devices/browser-takeover/turn-a/wait-a/complete')
    return new Response(null, { status: 204 })
  })
  const result = await session.state.viewer.controlViewer({ ...lease, action: 'release' })
  assert.equal(result.inputEnabled, false)
  assert.equal(session.state.phase, 'finished')
  assert.equal(session.state.viewer, null)
  assert.equal(fixture.storage.getItem(keyA), null)
})

test('交还结果确认也失败时保留意图，当前页可直接重试确认', async t => {
  const fixture = await setup(t, [[keyA, `ready:${tokenA}`]])
  const session = fixture.create()
  session.select(targetA)
  fixture.respond(() => { throw new TypeError('网络中断') })
  await assert.rejects(session.state.viewer.controlViewer({ ...lease, action: 'release' }))
  assert.equal(session.state.phase, 'returning')
  assert.equal(session.state.busy, false)
  assert.equal(fixture.storage.getItem(keyA), `returning:${tokenA}`)
  fixture.respond(() => new Response(null, { status: 204 }))
  await session.recover()
  assert.equal(session.state.phase, 'finished')
})

test('直接交还只有服务端确认 inputEnabled 为 false 才发布完成', async t => {
  const fixture = await setup(t, [[keyA, `ready:${tokenA}`]])
  const session = fixture.create()
  session.select(targetA)
  fixture.respond(() => Response.json({ ...lease, mode: 'human' }))
  await session.state.viewer.controlViewer({ ...lease, action: 'release' })
  assert.equal(session.state.phase, 'returning')
  assert.equal(fixture.storage.getItem(keyA), `returning:${tokenA}`)
  const response = Promise.withResolvers()
  fixture.respond(() => response.promise)
  const release = session.state.viewer.controlViewer({ ...lease, action: 'release' })
  assert.equal(session.state.phase, 'returning')
  response.resolve(Response.json({ ...lease, mode: 'agent' }))
  await release
  assert.equal(session.state.phase, 'finished')
  assert.equal(session.state.viewer, null)
  assert.equal(fixture.storage.getItem(keyA), null)
})

test('恢复期间切换目标，旧完成响应不能污染新目标或清除其凭据', async t => {
  const fixture = await setup(t, [[keyA, `returning:${tokenA}`], [keyB, `ready:${tokenB}`]])
  const response = Promise.withResolvers()
  fixture.respond(() => response.promise)
  const session = fixture.create()
  const recovering = session.select(targetA)
  session.select(targetB)
  const viewer = session.state.viewer
  response.resolve(new Response(null, { status: 204 }))
  await recovering
  assert.equal(session.state.key, keyB)
  assert.equal(session.state.phase, 'ready')
  assert.equal(session.state.busy, false)
  assert.equal(session.state.viewer, viewer)
  assert.equal(fixture.storage.getItem(keyB), `ready:${tokenB}`)
  assert.equal(fixture.storage.getItem(keyA), `returning:${tokenA}`, '旧页不发布终态，原目标可再次恢复')
})

test('complete 尚未交还时恢复只读观看，status 不能直接充当完成确认', async t => {
  const fixture = await setup(t, [[keyA, `returning:${tokenA}`]])
  fixture.respond(() => Response.json({ detail: { code: 'browser_takeover_not_returned', message: '尚未交还' } }, { status: 409 }))
  const session = fixture.create()
  await session.select(targetA)
  assert.equal(session.state.phase, 'returning')
  assert.ok(session.state.viewer)
  await assert.rejects(session.state.viewer.controlViewer({ ...lease, action: 'takeover' }))
  const confirmation = Promise.withResolvers()
  fixture.respond(request => request.url.endsWith('/control')
    ? Response.json({ ...lease, mode: 'agent' }) : confirmation.promise)
  const checking = session.state.viewer.controlViewer({ ...lease, action: 'status' })
  // 等待 HTTP JSON 消费后进入 complete，不依赖时间轮询。
  await setImmediate()
  assert.equal(fixture.requests.at(-1).url.endsWith('/complete'), true)
  assert.equal(session.state.phase, 'returning')
  confirmation.resolve(new Response(null, { status: 204 }))
  const result = await checking
  assert.deepEqual(result, { ...lease, inputEnabled: false })
  assert.equal(session.state.phase, 'finished')
})

test('观看失效后 recover 让服务端确认交还结果', async t => {
  const fixture = await setup(t, [[keyA, `ready:${tokenA}`]])
  const session = fixture.create()
  session.select(targetA)
  fixture.respond(() => new Response(null, { status: 204 }))
  assert.equal(await session.recover(), true)
  assert.equal(fixture.requests.at(-1).url, '/api/devices/browser-takeover/turn-a/wait-a/complete')
  assert.equal(session.state.phase, 'finished')
  assert.equal(session.state.viewer, null)
  assert.equal(fixture.storage.getItem(keyA), null)
})

test('观看失效但尚未交还时 recover 保留当前观看', async t => {
  const fixture = await setup(t, [[keyA, `ready:${tokenA}`]])
  const session = fixture.create()
  session.select(targetA)
  const viewer = session.state.viewer
  fixture.respond(() => Response.json({ detail: { code: 'browser_takeover_not_returned', message: '尚未交还' } }, { status: 409 }))
  assert.equal(await session.recover(), false)
  assert.equal(session.state.phase, 'ready')
  assert.equal(session.state.viewer, viewer)
  assert.equal(fixture.storage.getItem(keyA), `ready:${tokenA}`)
})

test('兑换响应丢失与页面重载后重试沿用同一个 viewer_token', async t => {
  const fixture = await setup(t)
  fixture.respond(() => { throw new TypeError('兑换响应丢失') })
  const session = fixture.create()
  session.select(targetA)
  assert.equal(await session.redeem('c'.repeat(64)), false)
  const token = fixture.requests[0].body.viewer_token
  assert.match(token, /^[a-f0-9]{64}$/)
  assert.equal(fixture.storage.getItem(keyA), `pending:${token}`)
  session.dispose()
  fixture.respond(() => new Response(null, { status: 204 }))
  const restored = fixture.create()
  restored.select(targetA)
  assert.equal(await restored.redeem('c'.repeat(64)), true)
  assert.equal(fixture.requests[1].body.viewer_token, token)
  assert.equal(fixture.requests[1].options.headers.Authorization, undefined)
  assert.equal(fixture.storage.getItem(keyA), `ready:${token}`)
  assert.equal(restored.state.phase, 'ready')
})

test('旧目标兑换或交还成功都不能更改后来选择的目标', async t => {
  const fixture = await setup(t, [[keyB, `ready:${tokenB}`]])
  const redemption = Promise.withResolvers()
  fixture.respond(() => redemption.promise)
  const session = fixture.create()
  session.select(targetA)
  const redeem = session.redeem('c'.repeat(64))
  session.select(targetB)
  redemption.resolve(new Response(null, { status: 204 }))
  assert.equal(await redeem, false)
  assert.equal(session.state.phase, 'ready')
  assert.equal(session.state.key, keyB)
  assert.equal(fixture.requests[0].options.signal.aborted, true)

  const releaseResponse = Promise.withResolvers()
  fixture.respond(() => releaseResponse.promise)
  const release = session.state.viewer.controlViewer({ ...lease, action: 'release' })
  session.select(targetA)
  releaseResponse.resolve(Response.json({ ...lease, mode: 'agent' }))
  await release
  assert.equal(session.state.key, keyA)
  assert.equal(session.state.phase, 'pending')
  assert.equal(fixture.storage.getItem(keyB), `returning:${tokenB}`)
})
