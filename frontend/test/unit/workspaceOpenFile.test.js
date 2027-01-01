import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { mountWorkspaceView } from '../helpers/workspaceView.js'

test('工作区消费文件打开参数，保留其他参数且后续可再次请求同一文件', async (t) => {
  const path = '/agents/MEMORY.md'
  const { state, route, replacements, boundary } = await mountWorkspaceView(t, { path })
  const open = t.mock.method(boundary, 'openWorkspaceFile')

  // 路由变化会触发页面自己的监听器，等待它完成目录和预览读取。
  route.query = { tab: 'devices', open: path, other: 'retained' }
  assert.equal(state.devicesActive.value, false, '显式文件打开请求优先于设备页')
  await setImmediate()
  assert.equal(state.selectedPreviewPath.value, path)
  assert.deepEqual(route.query, { other: 'retained' })
  assert.equal(open.mock.callCount(), 1)

  state.closePreview()
  route.query.open = path
  await setImmediate()
  assert.equal(state.selectedPreviewPath.value, path)
  assert.equal(replacements.length, 2)
  assert.equal(open.mock.callCount(), 2)

  state.closePreview()
  const preview = Promise.withResolvers()
  open.mock.mockImplementationOnce(() => preview.promise)
  route.query.open = path
  await setImmediate()
  assert.equal(open.mock.callCount(), 3)
  assert.equal(state.selectedPreviewPath.value, path)
  route.query.open = '/agents/USER.md'
  preview.resolve({})
  await setImmediate()
  assert.equal(route.query.open, '/agents/USER.md', '不消费更新后的另一个打开请求')
  assert.equal(replacements.length, 2)
})
