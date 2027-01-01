import assert from 'node:assert/strict'
import test from 'node:test'
import { releaseFilePreviewCacheEntry, readFilePreview } from '../../src/modules/workspace/model/filePreviewCache.js'

import {
  createFilesystemRefreshGate,
  expandedKeysAfterFilesystemRefresh,
  refreshExpandedTree,
  shouldRefreshActivePreview,
  startAgentPanelFilesystemPolling
} from '../../src/modules/session/model/agentPanelFilesystemPolling.js'

test('agent panel polls live files every 5 seconds and stops on cleanup', async () => {
  let callback
  let interval
  let cleared
  let refreshes = 0

  const stop = startAgentPanelFilesystemPolling({
    refresh: async () => {
      refreshes += 1
    },
    setIntervalFn: (next, milliseconds) => {
      callback = next
      interval = milliseconds
      return 42
    },
    clearIntervalFn: (timer) => {
      cleared = timer
    }
  })

  assert.equal(interval, 5000)
  callback()
  await Promise.resolve()
  assert.equal(refreshes, 1)

  stop()
  assert.equal(cleared, 42)
})

test('filesystem refreshes are isolated by thread and stale responses cannot commit', () => {
  const gate = createFilesystemRefreshGate()

  assert.equal(gate.begin('thread-a'), true)
  assert.equal(gate.begin('thread-a'), false)
  assert.equal(gate.begin('thread-b'), true)
  assert.equal(gate.canCommit('thread-a', 'thread-b'), false)
  assert.equal(gate.canCommit('thread-b', 'thread-b'), true)

  gate.finish('thread-a')
  assert.equal(gate.begin('thread-a'), true)
})

test('ensured filesystem refresh is queued while the same thread is in flight', () => {
  const gate = createFilesystemRefreshGate()

  assert.equal(gate.begin('thread-a'), true)
  assert.equal(gate.begin('thread-a', { ensure: true }), false)
  assert.equal(gate.finish('thread-a'), true)
  assert.equal(gate.begin('thread-a'), true)
  assert.equal(gate.finish('thread-a'), false)
})

test('silent filesystem polling preserves expanded directories', () => {
  const expanded = ['/project/outputs', '/project/uploads']

  assert.equal(expandedKeysAfterFilesystemRefresh(expanded, { silent: true }), expanded)
  assert.deepEqual(expandedKeysAfterFilesystemRefresh(expanded, { silent: false }), [])
})

test('silent filesystem polling reloads every visible expanded subtree', async () => {
  const initial = [
    {
      key: '/project/outputs',
      children: [
        {
          key: '/project/outputs/nested',
          children: [{ key: '/project/outputs/nested/old.txt', fileData: { size: 1 } }]
        }
      ]
    }
  ]
  const requested = []
  const refreshed = await refreshExpandedTree(
    initial,
    ['/project/outputs/nested', '/project/outputs'],
    async (path) => {
      requested.push(path)
      if (path === '/project/outputs') {
        return [{ key: '/project/outputs/nested', children: [] }]
      }
      return [{ key: '/project/outputs/nested/new.txt', fileData: { size: 8 } }]
    }
  )

  assert.deepEqual(requested, ['/project/outputs', '/project/outputs/nested'])
  assert.deepEqual(refreshed[0].children[0].children, [
    { key: '/project/outputs/nested/new.txt', fileData: { size: 8 } }
  ])
})

test('silent filesystem polling does not reload directories prefetched in the same pass', async () => {
  const requested = []
  await refreshExpandedTree(
    [
      {
        key: '/outputs',
        children: [{ key: '/outputs/nested', children: [] }]
      }
    ],
    ['/outputs', '/outputs/nested'],
    async (path) => {
      requested.push(path)
      return []
    },
    ['/outputs']
  )

  assert.deepEqual(requested, ['/outputs/nested'])
})

test('active preview refreshes only when Project metadata changes', () => {
  const current = { path: '/project/report.txt', size: 3, modified_at: 'old' }

  assert.equal(
    shouldRefreshActivePreview(current, {
      path: current.path,
      size: 3,
      modified_at: 'new'
    }),
    true
  )
  assert.equal(shouldRefreshActivePreview(current, { ...current }), false)
  assert.equal(shouldRefreshActivePreview({ ...current, artifact: true }, null), false)
  assert.equal(
    shouldRefreshActivePreview(
      { ...current, artifact: true },
      { ...current, modified_at: 'new' }
    ),
    true
  )
})

test('预览刷新释放旧 URL，重新读取共享结果，保留其他会话的同名文件', async () => {
  const key = 'a:/report'
  const other = 'b:/report'
  const cache = new Map()
  const current = () => key
  const revoked = []
  await readFilePreview(cache, key, async () => ({ previewUrl: 'blob:old' }), current)
  await readFilePreview(cache, other, async () => ({ content: 'other' }), current)
  releaseFilePreviewCacheEntry(cache, key, url => revoked.push(url))
  const load = Promise.withResolvers()
  const first = readFilePreview(cache, key, () => load.promise, current)
  const shared = readFilePreview(cache, key, () => assert.fail('不应重复读取'), current)
  load.resolve({ content: 'fresh' })
  assert.equal((await first).content, 'fresh')
  assert.equal(await shared, await first)
  assert.deepEqual(revoked, ['blob:old'])
  assert.equal((await readFilePreview(cache, other, null, current)).content, 'other')
})

test('失效的请求失败不能移除同路径的新预览', async () => {
  const cache = new Map()
  const pending = Promise.withResolvers()
  const current = () => 'a:/report'
  const old = readFilePreview(cache, current(), () => pending.promise, current)
  releaseFilePreviewCacheEntry(cache, current())
  const replacement = await readFilePreview(cache, current(), async () => ({ content: 'new' }), current)
  pending.reject(new Error('late failure'))
  assert.equal(await old, null)
  assert.equal(await readFilePreview(cache, current(), null, current), replacement)
})
