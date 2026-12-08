import assert from 'node:assert/strict'
import test from 'node:test'
import { installBrowserHandoff } from '../../../docker/cube/browser_handoff.mjs'

const settled = () => new Promise((resolve) => setTimeout(resolve, 0))

const deferred = () => {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}

async function fixture(saved, options, observeResult = { observation_id: 'fresh' }) {
  const store = saved ?? {}
  const effects = []
  let activeTab = { id: 10, url: 'https://example.test/form' }
  const openTabs = new Map([[activeTab.id, activeTab]])
  const chrome = {
    storage: { local: {
      get: async () => structuredClone(store),
      set: async (values) => Object.assign(store, structuredClone(values))
    } },
    tabs: {
      query: async () => [activeTab],
      get: async (id) => openTabs.get(id) ?? null
    },
    debugger: { detach: async ({ tabId }) => effects.push(['detach', tabId]) }
  }
  class Tabs {
    tasks = new Map([['session', { id: 'session', tabId: 10, attached: true, observation: { id: 'old' }, revision: 0 }]])
    ownedTabs = new Set([10])
    async persistOwnership() { store.owned_task_tabs = [...this.ownedTabs] }
    async removeOwned(id) {
      if (!this.ownedTabs.has(id)) return
      if (this.removal) await this.removal.promise
      effects.push(['close', id])
      this.ownedTabs.delete(id)
    }
  }
  class Bridge {
    tabs = new Tabs()
    async dispatch(request) {
      if (request.method === 'open' && !this.tabs.tasks.has(request.session_id)) {
        const referenced = new Set([...this.tabs.tasks.values()].map(session => session.tabId))
        if ([...this.tabs.ownedTabs].some(id => !referenced.has(id))) {
          return { status: 'failed', error: { code: 'cleanup_failed' } }
        }
      }
      effects.push([request.method, this.tabs.tasks.get(request.session_id)?.tabId])
      if (request.block) await request.block.promise
      return { status: 'executed', result: request.method === 'observe' ? observeResult : { executed: true } }
    }
  }
  class Client {
    bridge = new Bridge()
    results = []
    result(...args) { this.results.push(args) }
    async dispatch(connection, message) {
      if (message.queued) await message.queued.promise
      const result = await this.bridge.dispatch({
        id: message.operation_id, session_id: message.session_id ?? 'session',
        method: message.method ?? 'act', block: message.block
      })
      this.results.push(result)
      return result
    }
  }
  const control = installBrowserHandoff(Client, Bridge, Tabs, chrome, options)
  const client = new Client()
  await control(client, { action: 'status' })
  return {
    client, effects, store, control: (action) => control(client, { action }),
    setTab: (tab) => { activeTab = tab; openTabs.set(tab.id, tab) }
  }
}

test('takeover blocks newly arriving and queued actions before acknowledging, and drains the issued action', async () => {
  const h = await fixture()
  const block = deferred()
  const queued = deferred()
  const running = h.client.dispatch({}, { operation_id: 'running', block })
  const waiting = h.client.dispatch({}, { operation_id: 'queued', queued })
  await Promise.resolve()
  assert.deepEqual(h.effects, [['act', 10]])
  const takeover = h.control('takeover')
  await Promise.resolve()
  assert.deepEqual(await h.control('status'), { mode: 'requesting' })
  await h.client.dispatch({}, { operation_id: 'late' })
  queued.resolve()
  const rejected = await waiting
  assert.equal(rejected.status, 'refused')
  assert.deepEqual(h.effects, [['act', 10]])
  block.resolve()
  await running
  assert.deepEqual(await takeover, { mode: 'requesting' })
  await settled()
  assert.deepEqual(await h.control('status'), { mode: 'human' })
  assert.deepEqual(h.effects, [['act', 10]])
})

test('takeover that cannot finish draining returns to agent control and never grants input', async () => {
  const h = await fixture(undefined, { drainTimeoutMs: 20 })
  const block = deferred()
  const running = h.client.dispatch({}, { operation_id: 'running', block })
  await Promise.resolve()
  assert.deepEqual(await h.control('takeover'), { mode: 'requesting' })
  await new Promise((resolve) => setTimeout(resolve, 80))
  assert.deepEqual(await h.control('status'), { mode: 'agent' })
  assert.equal(h.store.yuxi_browser_handoff_v1.mode, 'agent')
  const resumed = await h.client.dispatch({}, { operation_id: 'resumed' })
  assert.equal(resumed.status, 'executed')
  block.resolve()
  await running
})

test('a queued action remains fenced even after takeover is released', async () => {
  const h = await fixture()
  const queued = deferred()
  const waiting = h.client.dispatch({}, { operation_id: 'old', queued })
  await Promise.resolve()
  await h.control('takeover')
  await settled()
  await h.control('release')
  queued.resolve()
  assert.equal((await waiting).status, 'refused')
  assert.equal(h.effects.some(([method]) => method === 'act'), false)
})

test('release returns control, invalidates old observations and requires observing the user-selected tab', async () => {
  const h = await fixture()
  await h.control('takeover')
  await settled()
  h.setTab({ id: 20, url: 'https://example.test/selected' })
  assert.deepEqual(await h.control('release'), { mode: 'agent' })
  assert.equal(h.client.bridge.tabs.tasks.has('session'), false)
  assert.deepEqual(h.store.owned_task_tabs, [])
  const stale = await h.client.dispatch({}, { operation_id: 'stale', method: 'evaluate' })
  assert.equal(stale.error.code, 'browser_observation_required')
  await h.client.dispatch({}, { operation_id: 'observe', method: 'observe' })
  await h.client.dispatch({}, { operation_id: 'fresh', method: 'act' })
  await h.client.bridge.tabs.removeOwned(10)
  assert.deepEqual(h.effects, [['detach', 10], ['observe', 20], ['act', 20]])
})

test('expired aBridge task can re-observe the current tab without opening or navigating another one', async () => {
  const h = await fixture()
  await h.control('takeover')
  await settled()
  h.client.bridge.tabs.tasks.clear()
  h.setTab({ id: 20, url: 'https://example.test/selected' })
  await h.control('release')
  await h.client.dispatch({}, { operation_id: 'new-observe', method: 'observe', session_id: 'new-session' })
  assert.equal(h.client.bridge.tabs.tasks.get('new-session').tabId, 20)
  assert.deepEqual(h.effects, [['observe', 20]])
})

test('handback refuses open until observing the selected tab has failed', async () => {
  const h = await fixture()
  await h.control('takeover')
  await settled()
  h.setTab({ id: 30, url: 'chrome://newtab/' })
  await h.control('release')
  const premature = await h.client.dispatch({}, { operation_id: 'premature', method: 'open', session_id: 'new-session' })
  assert.equal(premature.error.code, 'browser_observation_required')
  const blocked = await h.client.dispatch({}, { operation_id: 'observe', method: 'observe', session_id: 'new-session' })
  assert.equal(blocked.error.code, 'browser_active_tab_unavailable')
  const opened = await h.client.dispatch({}, { operation_id: 'open', method: 'open', session_id: 'new-session' })
  assert.equal(opened.status, 'executed')
  assert.deepEqual(h.store.owned_task_tabs, [])
  h.setTab({ id: 31, url: 'https://example.test/opened' })
  await h.client.dispatch({}, { operation_id: 'observe-after-open', method: 'observe', session_id: 'new-session' })
  assert.equal(h.client.bridge.tabs.tasks.get('new-session').tabId, 31)
})

test('human control keeps every tab open while handback restores agent tab cleanup', async () => {
  const h = await fixture()
  await h.control('takeover')
  await settled()
  await h.client.bridge.tabs.removeOwned(10)
  assert.deepEqual(h.effects, [])
  await h.control('release')
  await h.client.bridge.tabs.removeOwned(10)
  assert.deepEqual(h.effects, [['detach', 10]])
  h.client.bridge.tabs.ownedTabs.add(20)
  await h.client.bridge.tabs.removeOwned(20)
  assert.deepEqual(h.effects, [['detach', 10], ['close', 20]])
})

test('worker restart and read-only status never release durable human control', async () => {
  const h = await fixture()
  await h.control('takeover')
  await settled()
  const restarted = await fixture(h.store)
  assert.deepEqual(await restarted.control('status'), { mode: 'human' })
  await restarted.client.dispatch({}, { operation_id: 'forbidden' })
  await restarted.client.bridge.tabs.removeOwned(10)
  assert.deepEqual(restarted.effects, [])
  assert.deepEqual(await restarted.control('status'), { mode: 'human' })
})

test('direct executor dispatch cannot bypass the transport admission guard', async () => {
  const h = await fixture()
  const result = await h.client.bridge.dispatch({ id: 'forged', method: 'act', session_id: 'session' })
  assert.equal(result.status, 'refused')
  assert.deepEqual(h.effects, [])
})

test('release without confirmed human control never returns control', async () => {
  const h = await fixture()
  await assert.rejects(h.control('release'), /state changed/)
  assert.deepEqual(h.effects, [])
  assert.equal(h.store.yuxi_browser_handoff_v1, undefined)
})

test('an observation without an id never satisfies the post-handback requirement', async () => {
  const h = await fixture(undefined, undefined, { error: 'observation_error' })
  await h.control('takeover')
  await settled()
  h.setTab({ id: 20, url: 'https://example.test/selected' })
  await h.control('release')
  const observed = await h.client.dispatch({}, { operation_id: 'observe', method: 'observe' })
  assert.equal(observed.status, 'executed')
  const refused = await h.client.dispatch({}, { operation_id: 'act', method: 'act' })
  assert.equal(refused.error.code, 'browser_observation_required')
  const open = await h.client.dispatch({}, { operation_id: 'open', method: 'open' })
  assert.equal(open.error.code, 'browser_observation_required')
})

test('takeover waits for an already issued native tab closure', async () => {
  const h = await fixture()
  const tabs = h.client.bridge.tabs
  tabs.removal = deferred()
  const removing = tabs.removeOwned(10)
  await Promise.resolve()
  assert.deepEqual(await h.control('takeover'), { mode: 'requesting' })
  await settled()
  assert.deepEqual(await h.control('status'), { mode: 'requesting' })
  tabs.removal.resolve()
  await removing
  await settled()
  assert.deepEqual(await h.control('status'), { mode: 'human' })
  assert.deepEqual(h.effects, [['close', 10]])
})
