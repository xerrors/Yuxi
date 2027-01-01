import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createPinia, disposePinia } from 'pinia'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'
import { createRenderer, createSSRApp, h, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'

/** 提供可控的慢请求，验证真实组件的可观察状态。 */
function deferred() {
  let resolve
  let reject
  const promise = new Promise((done, fail) => {
    resolve = done
    reject = fail
  })
  return { promise, resolve, reject }
}

const models = { fixture: { models: [{ spec: 'fixture:chat', display_name: '测试模型' }] } }

test('模型弹层的加载、关闭和失败重试', async (t) => {
  const previousStorage = globalThis.localStorage
  globalThis.localStorage = { getItem: () => null, setItem() {} }
  const server = await createTestServer({
    server: { middlewareMode: true, hmr: false },
    appType: 'custom',
    plugins: [
      {
        name: 'model-selector-requests',
        enforce: 'pre',
        load(id) {
          if (id.endsWith('/src/apis/system_api.js'))
            return 'export const modelProviderApi = globalThis.__modelSelectorApi'
          if (id.endsWith('/src/modules/settings/model/modelMetadata.js'))
            return `
          export const loadModelMetadataCatalog = () => globalThis.__modelSelectorCatalog.promise
          export const resolveModelDisplayMetadata = () => ({ matched: false })`
        }
      }
    ]
  })
  try {
    let request
    let requestedType
    globalThis.__modelSelectorApi = {
      getV2Models: (type) => {
        requestedType = type
        return request.promise
      },
      refreshModelCache: async () => ({ success: true })
    }
    const { default: ModelSelector } = await server.ssrLoadModule(
      '/src/modules/agents/ui/ModelSelectorComponent.vue'
    )
    const withUser = (app) => {
      const pinia = createPinia()
      t.after(() => disposePinia(pinia))
      return app.use(pinia)
    }
    const setup = async (overrides = {}, mountedTest) => {
      let component
      const root = {
        setup() {
          component = ModelSelector.setup(
            { disabled: false, size: 'nano', model_spec: '', modelType: 'chat', ...overrides },
            { expose() {}, emit() {} }
          )
          return () => h('div')
        }
      }
      if (mountedTest) {
        // 身份切换和目录检查依赖客户端的挂载与监听。
        const renderer = createRenderer({
          createElement: () => ({}), insert() {}, remove() {}, parentNode: () => null
        })
        const app = withUser(renderer.createApp(root))
        app.provide(ssrContextKey, { modules: new Set() })
        app.mount({})
        mountedTest.after(() => app.unmount())
      } else {
        await renderToString(withUser(createSSRApp(root)))
      }
      return component
    }

    await t.test(
      '未完成请求时立即展开，关闭后完成请求也不重新打开',
      { timeout: 2000 },
      async () => {
        request = deferred()
        globalThis.__modelSelectorCatalog = deferred()
        const component = await setup()
        component.handleOpenChange(true)
        assert.equal(component.dropdownOpen.value, true)
        assert.equal(component.loadingV2Models.value, true)
        component.handleOpenChange(false)
        request.resolve({ success: true, data: models })
        await component.fetchV2Models()
        assert.equal(component.dropdownOpen.value, false)
        assert.equal(component.loadingV2Models.value, false)
        assert.deepEqual(component.v2Models.value, models)
      }
    )

    await t.test('目录先显示，不等待可选元数据', { timeout: 2000 }, async () => {
      request = deferred()
      globalThis.__modelSelectorCatalog = deferred()
      const component = await setup()
      component.handleOpenChange(true)
      request.resolve({ success: true, data: models })
      await component.fetchV2Models()
      assert.equal(component.loadingV2Models.value, false)
      assert.equal(component.hasFilteredModels.value, true)
      assert.equal(component.dropdownOpen.value, true)
    })

    await t.test('请求失败保留展开并提供错误，重试成功清除错误', { timeout: 2000 }, async () => {
      request = deferred()
      globalThis.__modelSelectorCatalog = deferred()
      const component = await setup()
      component.handleOpenChange(true)
      request.reject(new Error('fixture unavailable'))
      await component.fetchV2Models()
      assert.equal(component.dropdownOpen.value, true)
      assert.equal(component.loadingV2Models.value, false)
      assert.ok(component.modelsError.value)
      request = deferred()
      const retry = component.fetchV2Models()
      request.resolve({ success: true, data: models })
      await retry
      assert.equal(component.modelsError.value, '')
      assert.deepEqual(component.v2Models.value, models)
    })
    await t.test('Embedding 和 Re-ranker 只展示各自目录，禁用时不打开', async () => {
      for (const modelType of ['embedding', 'rerank']) {
        request = deferred()
        const component = await setup({ modelType })
        component.handleOpenChange(true)
        request.resolve({ success: true, data: models })
        await component.fetchV2Models()
        assert.equal(requestedType, modelType)
        assert.deepEqual(component.v2Models.value, models)
        const disabled = await setup({ modelType, disabled: true })
        disabled.handleOpenChange(true)
        assert.equal(disabled.dropdownOpen.value, false)
        assert.equal(disabled.loadingV2Models.value, false)
      }
    })
    await t.test('嵌入模型检查随部门切换和菜单关闭停止，旧状态不覆盖新结果', async (t) => {
      const old = deferred()
      const closing = deferred()
      const checks = []
      globalThis.__modelSelectorApi.getModelStatusBySpec = (spec) => {
        checks.push(spec)
        if (checks.length === 1) return old.promise
        if (checks.length === 3) return closing.promise
        return Promise.resolve({ data: { status: 'available' } })
      }
      const component = await setup({ modelType: 'embedding' }, t)
      const open = async (...specs) => {
        request = deferred()
        component.handleOpenChange(true)
        request.resolve({ success: true, data: { fixture: { models: specs.map(spec => ({ spec })) } } })
        await setImmediate()
      }
      await open('shared', 'previous-only')
      await refreshProfile(server, component.userStore, { department_id: 2 })
      await setImmediate()
      assert.equal(component.dropdownOpen.value, false)
      await open('shared')
      old.resolve({ data: { status: 'unavailable' } })
      await setImmediate()
      assert.equal(component.getStatusClass('shared'), 'available')
      assert.deepEqual(checks, ['shared', 'shared'])

      await open('shared', 'next')
      closing.resolve({ data: { status: 'unavailable' } })
      component.handleOpenChange(false)
      await setImmediate()
      assert.deepEqual(checks, ['shared', 'shared', 'shared'])
    })
    await t.test('手动刷新返回时切换身份，不为新身份发起旧菜单的读取', async (t) => {
      const component = await setup({ modelType: 'rerank' }, t)
      const api = globalThis.__modelSelectorApi
      const refresh = deferred()
      const reads = t.mock.method(api, 'getV2Models', async () => ({ success: true, data: models }))
      t.mock.method(api, 'refreshModelCache', () => refresh.promise)
      component.handleOpenChange(true)
      await setImmediate()
      const pending = component.refreshCache()
      refresh.resolve({ success: true })
      component.userStore.applySession({ access_token: 'new-session', department_id: 2 })
      await pending
      assert.equal(reads.mock.callCount(), 1)
      assert.deepEqual(component.v2Models.value, {})
    })
    await t.test('嵌入和重排序模型表单保留 update:value 与 change 的选择结果', async () => {
      const { default: FormModelSelector } = await server.ssrLoadModule(
        '/src/modules/settings/ui/FormModelSelector.vue'
      )
      for (const modelType of ['embedding', 'rerank']) {
        const events = []
        let selector
        const app = createSSRApp(FormModelSelector, {
          modelType,
          'onUpdate:value': (value) => events.push(['update:value', value]),
          onChange: (value) => events.push(['change', value])
        })
        for (const tag of ['a-button', 'a-spin', 'a-input', 'a-dropdown']) {
          app.component(tag, { render: () => null })
        }
        app.mixin({
          created() {
            if (this.$.type === ModelSelector) selector = this.$
          }
        })
        await renderToString(withUser(app))
        assert.equal(selector.props.modelType, modelType)
        selector.setupState.handleSelectV2Model('fixture:selected')
        assert.deepEqual(events, [
          ['update:value', 'fixture:selected'],
          ['change', 'fixture:selected']
        ])
      }
    })

    await t.test('选中模型复用展开时读取的别名，再次打开和手动刷新各读取一次', async (t) => {
      const component = await setup({ modelType: 'rerank' })
      const spec = 'fixture:rerank'
      let alias = '初始别名'
      const reads = t.mock.method(globalThis.__modelSelectorApi, 'getV2Models', async () => ({
        success: true, data: { fixture: { models: [{ spec, display_name: alias }] } }
      }))
      component.handleOpenChange(true)
      await component.fetchV2Models()
      component.handleSelectV2Model(spec)
      component.props.model_spec = spec
      await component.syncResolvedModelAlias()
      assert.equal(component.displayModelText.value, alias)
      assert.equal(reads.mock.callCount(), 1)

      alias = '改名'
      component.handleOpenChange(true)
      await component.fetchV2Models()
      assert.equal(component.displayModelText.value, alias)
      assert.equal(reads.mock.callCount(), 2)

      alias = '刷新后'
      await component.refreshCache()
      assert.equal(component.displayModelText.value, alias)
      assert.equal(reads.mock.callCount(), 3)
    })

    await t.test('切换模型时丢弃旧目录返回的别名', async () => {
      request = deferred()
      const component = await setup({ model_spec: 'alpha:chat' })
      const stale = component.syncResolvedModelAlias()
      component.props.model_spec = 'beta:chat'
      request.resolve({
        success: true,
        data: {
          alpha: { models: [{ spec: 'alpha:chat', display_name: 'Alpha' }] },
          beta: { models: [{ spec: 'beta:chat', display_name: 'Beta' }] }
        }
      })
      await stale
      assert.equal(component.resolvedModelAlias.value, '')
      await component.syncResolvedModelAlias()
      assert.equal(component.resolvedModelAlias.value, 'Beta')
    })

    await t.test('检查中重复调用不产生第二个请求，完成后允许重试', async () => {
      const component = await setup({ model_spec: 'fixture:chat' })
      const statusRequest = deferred()
      let requests = 0
      globalThis.__modelSelectorApi.getModelStatusBySpec = () => {
        requests += 1
        return statusRequest.promise
      }
      const pending = component.checkCurrentModelStatus()
      await component.checkCurrentModelStatus()
      assert.equal(requests, 1)
      assert.equal(component.state.currentModelStatus, null)
      statusRequest.resolve({ data: { status: 'available' } })
      await pending
      await component.checkCurrentModelStatus()
      assert.equal(requests, 2)
      assert.equal(component.state.currentModelStatus.status, 'available')
    })

    await t.test('请求异常显示异常并保留详情，再次检查可以恢复通过', async () => {
      const component = await setup({ model_spec: 'fixture:chat' })
      globalThis.__modelSelectorApi.getModelStatusBySpec = async () => { throw new Error('测试连接失败') }
      await component.checkCurrentModelStatus()
      assert.equal(component.state.checkingStatus, false)
      assert.deepEqual(component.state.currentModelStatus, { status: 'error', message: '测试连接失败' })
      globalThis.__modelSelectorApi.getModelStatusBySpec = async () => ({ data: { status: 'available' } })
      await component.checkCurrentModelStatus()
      assert.equal(component.state.currentModelStatus.status, 'available')
    })

    await t.test('切换模型后不显示前一个模型迟到的通过或异常', async () => {
      for (const fails of [false, true]) {
        const component = await setup({ model_spec: 'fixture:before' })
        const statusRequest = deferred()
        globalThis.__modelSelectorApi.getModelStatusBySpec = () => statusRequest.promise
        const pending = component.checkCurrentModelStatus()
        component.props.model_spec = 'fixture:after'
        if (fails) statusRequest.reject(new Error('前一个模型的失败'))
        else statusRequest.resolve({ data: { status: 'available' } })
        await pending
        assert.equal(component.state.currentModelStatus, null)
        assert.equal(component.state.checkingStatus, false)
      }
    })
  } finally {
    await server.close()
    globalThis.localStorage = previousStorage
    delete globalThis.__modelSelectorApi
    delete globalThis.__modelSelectorCatalog
  }
})
