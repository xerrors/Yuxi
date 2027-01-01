import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'

async function setup(t) {
  const server = await createTestServer({ server: { middlewareMode: true }, appType: 'custom' })
  const pinia = setActivePinia(createPinia())
  t.after(async () => {
    disposePinia(pinia)
    await server.close()
  })
  const { modelProviderApi } = await server.ssrLoadModule('/src/apis/system_api.js')
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/index.js')
  const { invalidateModelDirectory, useModelDirectory } = await server.ssrLoadModule(
    '/src/modules/settings/model/modelDirectory.js'
  )
  return {
    server, user: useUserStore(),
    modelProviderApi,
    invalidateModelDirectory,
    directory: useModelDirectory('chat')
  }
}

function response(alias) {
  return {
    success: true,
    data: {
      alpha: {
        models: [
          { spec: 'alpha:chat', model_id: 'chat', display_name: alias },
          { spec: 'alpha:shared', model_id: 'shared', display_name: 'Alpha 共享' }
        ]
      },
      beta: { models: [{ spec: 'beta:shared', model_id: 'shared', display_name: 'Beta 共享' }] }
    }
  }
}

test('模型目录按 spec 与唯一 model_id 解析别名，并支持失效重载', async (t) => {
  const { modelProviderApi, directory, invalidateModelDirectory } = await setup(t)
  const reads = t.mock.method(modelProviderApi, 'getV2Models', async () => response('通用对话'))

  assert.equal(directory.resolveDisplayName({ spec: 'alpha:chat' }), '')
  const data = await directory.load()
  assert.equal(reads.mock.callCount(), 1)
  assert.deepEqual(Object.keys(data), ['alpha', 'beta'])
  assert.equal(directory.resolveDisplayName({ spec: 'alpha:chat' }), '通用对话')
  assert.equal(directory.resolveDisplayName({ modelId: 'chat' }), '通用对话')
  assert.equal(directory.resolveDisplayName({ modelId: 'shared' }), '')
  assert.equal(directory.resolveDisplayName({ spec: 'missing' }), '')

  await directory.load()
  assert.equal(reads.mock.callCount(), 1)
  invalidateModelDirectory('chat')
  await directory.load()
  assert.equal(reads.mock.callCount(), 2)
})

test('失效后乱序完成的在途旧响应不回写共享目录', async (t) => {
  const { modelProviderApi, directory, invalidateModelDirectory } = await setup(t)
  const pending = Promise.withResolvers()
  const reads = t.mock.method(modelProviderApi, 'getV2Models', async () => response('新别名'))
  reads.mock.mockImplementationOnce(() => pending.promise)
  const firstLoad = directory.load()
  invalidateModelDirectory('chat')
  const second = await directory.load()
  assert.equal(second.alpha.models[0].display_name, '新别名')

  pending.resolve(response('旧别名'))
  const staleResolved = await firstLoad
  assert.equal(staleResolved.alpha.models[0].display_name, '新别名')
  assert.equal(directory.resolveDisplayName({ spec: 'alpha:chat' }), '新别名')
  assert.equal(reads.mock.callCount(), 2)
})

test('另一选择器刷新成功后，旧请求失败不能遮住新目录', async (t) => {
  const { modelProviderApi, directory, invalidateModelDirectory } = await setup(t)
  const previous = Promise.withResolvers()
  const reads = t.mock.method(modelProviderApi, 'getV2Models', async () => response('刷新后'))
  reads.mock.mockImplementationOnce(() => previous.promise)
  const waiting = directory.load({ refresh: true })
  invalidateModelDirectory()
  const latest = await directory.load({ refresh: true })
  previous.reject(new Error('过期的目录请求失败'))
  assert.deepEqual(await waiting, latest)
  assert.equal(directory.resolveDisplayName({ spec: 'alpha:chat' }), '刷新后')
  assert.equal(reads.mock.callCount(), 2)
})

test('切换部门清除可见模型，旧请求不能替换新目录或复用新身份的结果', async (t) => {
  const { server, modelProviderApi, directory, user } = await setup(t)
  const reads = t.mock.method(modelProviderApi, 'getV2Models', async () => response('当前目录'))
  await directory.load()
  const pending = Promise.withResolvers()
  reads.mock.mockImplementationOnce(() => pending.promise)
  const previous = directory.load({ refresh: true })
  await refreshProfile(server, user, { department_id: 2 })
  assert.equal(directory.resolveDisplayName({ modelId: 'chat' }), '')
  assert.deepEqual(directory.data.value, {})
  await Promise.all([directory.load(), directory.load({ refresh: true })])
  assert.equal(reads.mock.callCount(), 3)
  pending.resolve(response('旧部门'))
  assert.deepEqual(await previous, {})
  assert.equal(directory.resolveDisplayName({ modelId: 'chat' }), '当前目录')
})
