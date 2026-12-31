import assert from 'node:assert/strict'
import test, { before, after } from 'node:test'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { routerKey } from 'vue-router'
import { createPinia, setActivePinia, disposePinia } from 'pinia'
import { message } from 'ant-design-vue'
import { createTestServer } from '../helpers/createTestServer.js'

let server
const pinia = createPinia()
const originalMessage = { error: message.error, success: message.success }
const previousStorage = globalThis.localStorage
before(async () => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  setActivePinia(pinia)
  server = await createTestServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom',
    plugins: [{ name: 'resource-api-boundaries', enforce: 'pre', load(id) {
      if (id.endsWith('/src/shared/model/theme.js')) return 'export const useThemeStore = () => ({ isDark: false })'
      if (id.endsWith('/src/apis/skill_api.js')) return 'export const skillApi = new Proxy({}, { get: (_, key) => globalThis.__resourceTest.skillApi?.[key] })'
      if (id.endsWith('/src/apis/mcp_api.js')) return 'export const mcpApi = new Proxy({}, { get: (_, key) => globalThis.__resourceTest.mcpApi?.[key] })'
    } }]
  })
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
  useUserStore(pinia).applySession({ access_token: 'test-token', role: 'admin' })
})
after(async () => {
  await server?.close()
  disposePinia(pinia)
  Object.assign(message, originalMessage)
  delete globalThis.__resourceTest
  if (previousStorage === undefined) delete globalThis.localStorage
  else globalThis.localStorage = previousStorage
})

/** 在真实资源弹窗中替换网络边界。 */
async function setupModal(file, props, dependencies) {
  globalThis.__resourceTest = dependencies
  if (dependencies.message) Object.assign(message, dependencies.message)
  const { default: component } = await server.ssrLoadModule(`/src/modules/extensions/ui/${file}.vue`)
  const events = []
  let modal
  const app = createSSRApp({ setup() {
    modal = component.setup(props, { expose() {}, emit: (...args) => events.push(args) })
    return () => h('div')
  } })
  app.use(pinia).provide(routerKey, {})
  await renderToString(app)
  return { modal, events }
}

test('允许全局共享时按全局发布，返回实际安装 slug 并保留原草稿权限', async () => {
  const calls = []
  const dependencies = {
    skillApi: {
      confirmPersonalSkillInstallDraft: () => assert.fail('共享入口不能发布到个人目录'),
      confirmSkillInstallDraft: async (draftId, share, slugs) => {
        calls.push({ draftId, share, slugs })
        return { data: [{ success: true, requested_slug: 'guide', slug: 'installed-guide' }] }
      },
      discardSkillInstallDraft: () => assert.fail('成功草稿已经消费')
    },
  }
  const flow = { kind: 'draft', drafts: [{ draft_id: 'draft', items: [{ slug: 'guide', success: true }],
    default_share_config: { version: 2, read_scope: { access_level: 'user', user_uids: ['owner'] } }, allowed_access_levels: ['global', 'user'] }] }
  const { modal, events } = await setupModal('SkillInstallFlowModal', { open: true, flow, target: 'shared' }, dependencies)
  assert.equal(modal.installTarget.value, 'shared')
  await modal.installDrafts()
  await modal.finishFlow()
  assert.equal(calls.length, 1)
  assert.equal(calls[0].draftId, 'draft')
  assert.deepEqual(calls[0].slugs, ['guide'])
  assert.equal(calls[0].share.read_scope.access_level, 'global')
  assert.deepEqual(calls[0].share.read_scope.user_uids, [])
  assert.equal(flow.drafts[0].default_share_config.read_scope.access_level, 'user')
  assert.deepEqual(events, [['completed', { success: 1, failed: 0, slugs: ['installed-guide'] }], ['close']])
})

test('没有全局权限时，发布范围沿用草稿中的指定用户', async () => {
  const scope = { access_level: 'user', department_ids: [], user_uids: ['owner'] }
  const flow = { kind: 'draft', drafts: [{
    draft_id: 'draft', items: [{ slug: 'guide' }], allowed_access_levels: ['user', 'department'],
    default_share_config: { version: 2, read_scope: scope, manage_scope: null }
  }] }
  const { modal } = await setupModal('SkillInstallFlowModal', { open: true, flow, target: 'shared' }, {})
  assert.deepEqual(modal.shareConfig.value.read_scope, scope)
})

test('个人安装重试只提交失败项，保留解析失败记录，不恢复已移除的条目', async () => {
  const calls = []
  const flow = { kind: 'draft', drafts: [{
    draft_id: 'draft', source_type: 'upload', items: [{ slug: 'failed' }, { slug: 'removed' }],
    failures: [{ slug: 'invalid', error: 'invalid format' }]
  }] }
  const { modal } = await setupModal('SkillInstallFlowModal', { open: true, flow }, {
    skillApi: { confirmPersonalSkillInstallDraft: async (id, slugs) => {
      calls.push([id, slugs])
      return { data: [{ success: calls.length > 1, slug: 'failed' }] }
    } }
  })
  modal.removeReviewItem(modal.reviewItems.value.find(item => item.slug === 'removed'))
  await modal.installDrafts()
  await modal.retryFailedItems()
  assert.deepEqual(modal.readyItems.value.map(item => item.slug), ['failed'])
  await modal.installDrafts()
  assert.deepEqual(calls, [['draft', ['failed']], ['draft', ['failed']]])
  assert.deepEqual(modal.failedInstallItems.value.map(item => item.slug), ['invalid'])
  assert.equal(modal.successfulInstallCount.value, 1)
})

test('远程失败项无法复用草稿时，丢弃旧草稿并只请求失败项', async () => {
  const calls = []
  const flow = { kind: 'draft', drafts: [{
    draft_id: 'old', items: [{ slug: 'removed' }], source_type: 'remote', source: 'owner/repo'
  }] }
  const { modal } = await setupModal('SkillInstallFlowModal', { open: true, flow }, {
    skillApi: {
      discardSkillInstallDraft: async id => calls.push(id),
      prepareRemoteSkills: async request => {
        calls.push(request)
        return { data: { draft_id: 'new', items: [{ slug: 'failed' }] } }
      }
    }
  })
  modal.installItems.value = [{
    status: 'failed', slug: 'failed', draft_id: 'old', source_type: 'remote', source: 'owner/repo'
  }]
  await modal.retryFailedItems()
  assert.deepEqual(calls, ['old', { source: 'owner/repo', skills: ['failed'] }])
  assert.deepEqual(modal.readyItems.value.map(item => item.slug), ['failed'])
})

test('独立 MCP 发布等待时禁止重复提交与关闭，成功才返回资源标识', async () => {
  let resolveCreate
  const calls = []
  const { modal, events } = await setupModal('McpFormModal', { open: true, editMode: false, editData: null }, {
    message: { success() {}, error: (message) => assert.fail(message) },
    mcpApi: { createMcpServer: (data) => { calls.push(data); return new Promise((resolve) => { resolveCreate = resolve }) } }
  })
  Object.assign(modal.form, { slug: 'query', name: '查询', url: 'https://example.com/mcp', auth_mode: 'none' })
  const request = modal.handleFormSubmit()
  await modal.handleFormSubmit()
  modal.visible.value = false
  assert.equal(modal.formLoading.value, true)
  assert.equal(calls.length, 1)
  assert.deepEqual(events, [])
  assert.equal(calls[0].slug, 'query')
  resolveCreate({ success: true, data: { slug: 'query', enabled: true } })
  await request
  assert.equal(modal.formLoading.value, false)
  assert.deepEqual(events, [['update:open', false], ['submitted', { slug: 'query', enabled: true }]])
})

test('停用共享技能的回执不能覆盖同名个人技能的预览和卸载目标', async () => {
  const update = Promise.withResolvers()
  const shared = { slug: 'guide', name: '共享指南', source_scope: 'shared', enabled: true }
  const personal = { slug: 'guide', name: '个人指南', source_scope: 'personal' }
  const { modal: list } = await setupModal('SkillCardList', {}, {
    skillApi: {
      listSkillCards: async () => ({ data: [shared, personal] }),
      getPersonalSkillFile: async () => ({ data: { content: '个人内容' } }),
      updateSkillEnabled: () => update.promise
    },
    message: { success() {} }
  })
  await list.fetchSkills()
  const [sharedCard, personalCard] = list.filteredInstalledSkills.value
  const pending = list.handleToggleSkillEnabled(sharedCard)
  await list.openSkillPreview(personalCard)
  update.resolve({ data: { ...shared, enabled: false } })
  await pending

  assert.equal(list.filteredInstalledSkills.value[0].enabled, false)
  assert.equal(list.previewSkill.value.source_scope, 'personal')
  assert.equal(list.skillPreviewMarkdown.value, '个人内容')
})
