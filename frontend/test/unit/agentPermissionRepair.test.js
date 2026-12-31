import assert from 'node:assert/strict'
import test, { afterEach } from 'node:test'
import { createRenderer, nextTick, ref, ssrContextKey } from 'vue'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { matchedRouteKey, routerKey } from 'vue-router'
import { message, Modal } from 'ant-design-vue'
import { refreshProfile } from '../helpers/refreshProfile.js'
import { createTestServer } from '../helpers/createTestServer.js'

const cleanups = []
afterEach(async () => { while (cleanups.length) await cleanups.pop()() })
const renderer = createRenderer({
  createElement: () => ({ children: [] }), createText: () => ({}), createComment: () => ({}),
  insert: (child, parent) => parent.children.push(child), remove() {}, setText() {}, setElementText() {},
  parentNode: () => null, nextSibling: () => null, patchProp() {}
})
let currentServer

/** 在真实组件和 Store 中隔离接口及路由边界。 */
async function setupForm(detail, isAdmin = true, props = {}) {
  const writes = [], errors = [], successes = [], navigations = [], events = []
  const previousStorage = globalThis.localStorage
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const pinia = createPinia()
  setActivePinia(pinia)
  const server = await createTestServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom' })
  currentServer = server
  const { agentApi } = await server.ssrLoadModule('/src/apis/index.js')
  const { skillApi } = await server.ssrLoadModule('/src/apis/skill_api.js')
  const original = { getAgentBackends: agentApi.getAgentBackends, getAgentDetail: agentApi.getAgentDetail, getAgentBackendDetail: agentApi.getAgentBackendDetail,
    createAgent: agentApi.createAgent, updateAgent: agentApi.updateAgent,
    uploadAgentBoundSkill: agentApi.uploadAgentBoundSkill, getAgentBoundSkill: agentApi.getAgentBoundSkill }
  agentApi.getAgentBackends = async () => ({ backends: [] })
  agentApi.getAgentDetail = async () => detail
  agentApi.getAgentBackendDetail = async () => ({ configurable_items: {
    mcps: { name: 'MCP', kind: 'mcps', type: 'list', supports_all: true, default: 'all', options: [{ key: 'ready', name: '可用' }] },
    skills: { name: 'Skill', kind: 'skills', type: 'list', supports_all: true, default: 'all', options: [] },
    system_prompt: { kind: 'prompt', type: 'str', default: '后端角色' }
  } })
  agentApi.updateAgent = async (slug, payload) => {
    writes.push({ slug, payload: JSON.parse(JSON.stringify(payload)) })
    return { agent: { ...detail, ...payload, agent_id: slug } }
  }
  agentApi.createAgent = async (payload, file) => {
    writes.push({ payload: JSON.parse(JSON.stringify(payload)), file })
    return { agent: { ...payload, agent_id: payload.slug, can_run: true } }
  }
  const oldPrepare = skillApi.prepareSkillUpload
  agentApi.getAgentBoundSkill = async () => ({ skill: null })
  skillApi.prepareSkillUpload = async () => ({ data: { draft_id: 'draft', items: [{ slug: 'shared-guide' }] } })
  const { useAgentStore } = await server.ssrLoadModule('/src/modules/agents/model/agent.js')
  const { useUserStore } = await server.ssrLoadModule('/src/modules/identity/model/user.js')
  const store = useAgentStore(pinia)
  const user = useUserStore(pinia)
  user.applySession({ access_token: 'test', uid: 'admin', role: isAdmin ? 'superadmin' : 'user', department_id: 1 })
  const oldMessage = { error: message.error, warning: message.warning, success: message.success, info: message.info }
  Object.assign(message, { error: (value) => errors.push(value), warning: (value) => errors.push(value), success: (value) => successes.push(value), info: (value) => errors.push(value) })
  const record = { leaveGuards: new Set() }
  const router = { push: async (route) => { navigations.push(route) } }
  const { default: component } = await server.ssrLoadModule('/src/modules/agents/ui/AgentEditModal.vue')
  let form
  const app = renderer.createApp({ setup() {
    form = component.setup(props, { expose() {}, emit: (name, ...args) => events.push([name, ...args]) })
    return () => null
  } })
  app.use(pinia)
  app.provide(ssrContextKey, {})
  app.provide(routerKey, router)
  app.provide(matchedRouteKey, ref(record))
  app.mount({ children: [] })
  cleanups.push(async () => {
    app.unmount()
    Object.assign(agentApi, original)
    skillApi.prepareSkillUpload = oldPrepare
    Object.assign(message, oldMessage)
    disposePinia(pinia)
    await server.close()
    if (previousStorage === undefined) delete globalThis.localStorage
    else globalThis.localStorage = previousStorage
  })
  return { form, store, pinia, user, writes, errors, successes, navigations, events, routeGuards: [...record.leaveGuards], deps: { agentApi, skillApi } }
}

async function setupBoundPanel(form) {
  const { default: component } = await currentServer.ssrLoadModule('/src/modules/agents/ui/AgentBoundSkillPanel.vue')
  let panel
  const app = renderer.createApp({ setup() {
    panel = component.setup({
      agentSlug: 'bound-parent',
      setBusy: (busy) => { form.boundSkillSaving.value = busy }
    }, { expose() {} })
    return () => null
  } })
  app.provide(ssrContextKey, {})
  app.mount({ children: [] })
  let mounted = true
  const unmount = () => {
    if (mounted) app.unmount()
    mounted = false
  }
  cleanups.push(unmount)
  return { panel, unmount }
}

test('身份变化撤下放弃草稿的确认框，旧确认不再影响新表单', async (t) => {
  const { form, user } = await setupForm(null)
  const destroy = t.mock.fn()
  let confirm
  t.mock.method(Modal, 'confirm', (options) => {
    confirm = options.onOk
    return { destroy }
  })
  await form.openCreate()
  form.agentForm.name = '旧草稿'
  const closing = form.closeAgentModal()
  await refreshProfile(currentServer, user, { department_id: 2 })
  assert.equal(destroy.mock.callCount(), 1)
  assert.equal(await closing, false)
  await form.openCreate()
  confirm()
  await nextTick()
  assert.equal(form.showAgentModal.value, true)
  assert.notEqual(form.agentForm.name, '旧草稿')
})

test('切换部门或离开管理页后，原确认框不能删除智能体', async (t) => {
  const { store, user, pinia } = await setupForm(null)
  const agent = { agent_id: 'owned', name: '资料助手', can_manage: true }
  t.mock.method(store, 'fetchAgents', async () => {})
  const remove = t.mock.method(store, 'deleteAgent', async () => {})
  let confirm
  t.mock.method(Modal, 'confirm', (options) => {
    confirm = options.onOk
    return { destroy() {} }
  })
  const { default: component } = await currentServer.ssrLoadModule('/src/modules/agents/ui/AgentManagePanel.vue')
  let panel
  const app = renderer.createApp({ setup() {
    panel = component.setup({}, { expose() {} })
    return () => null
  } }).use(pinia).provide(ssrContextKey, {}).provide(routerKey, {})
  app.mount({ children: [] })
  store.agents = [agent]
  panel.deleteAgent(agent)
  await refreshProfile(currentServer, user, { department_id: 2 })
  store.agents = [agent]
  await confirm()
  assert.equal(remove.mock.callCount(), 0)
  panel.deleteAgent(agent)
  await confirm()
  assert.deepEqual(remove.mock.calls[0].arguments, ['owned'])
  panel.deleteAgent(agent)
  app.unmount()
  await confirm()
  assert.equal(remove.mock.callCount(), 1)
})

test('管理员打开坏配置不写入，明确保存以 slug 修复共享范围', async () => {
  const detail = {
    id: 90, agent_id: 'fixture-agent', slug: 'fixture-agent', name: '权限修复',
    backend_id: 'ChatbotAgent', can_manage: true, can_share: true, visibility: 'shared', share_config_invalid: true,
    share_config: { version: 2, read_scope: { access_level: 'department', department_ids: { 1: true } } }
  }
  const { form, store, writes, errors } = await setupForm(detail)
  await form.openEdit({ agent_id: 'fixture-agent' })
  assert.equal(form.showAgentModal.value, true)
  assert.equal(form.shareConfigNeedsRepair.value, true)
  assert.deepEqual(writes, [])
  assert.equal(store.selectedAgentId, null)
  assert.deepEqual(form.agentShareConfig.value, { version: 2, read_scope: null, manage_scope: null })
  await form.saveAgent()
  assert.deepEqual(errors, [])
  assert.equal(writes.length, 1)
  assert.equal(writes[0].slug, 'fixture-agent')
  assert.deepEqual(writes[0].payload.share_config, { version: 2, read_scope: null, manage_scope: null })
  assert.equal(form.showAgentModal.value, false)
  assert.equal(form.shareConfigNeedsRepair.value, false)
})

test('普通用户的私有智能体不提交共享配置，也不提供共享入口', async () => {
  const { form } = await setupForm({
    id: 91, agent_id: 'private-admin', name: '私有', backend_id: 'ChatbotAgent',
    visibility: 'private', can_manage: true, can_share: false,
    share_config: { version: 2, read_scope: null, manage_scope: null }
  }, false)
  await form.openEdit({ agent_id: 'private-admin' })
  assert.equal(form.hasAnyUnsavedChanges.value, false)
  assert.equal(Boolean(form.canEditAgentShareConfig.value), false)
  assert.equal('share_config' in form.buildAgentPayload(), false)
  assert.equal('publishing' in form, false)
})

test('只在新建时读可用后端，连点复用请求，关闭或更换部门使旧结果失效', async () => {
  const detail = { agent_id: 'original', name: '助理', visibility: 'private', can_manage: true }
  const { form, user, deps, errors } = await setupForm(detail)
  const reads = []
  deps.agentApi.getAgentBackends = () => {
    const read = Promise.withResolvers()
    reads.push(read)
    return read.promise
  }
  await form.openEdit(detail)
  await form.closeAgentModal()
  assert.equal(reads.length, 0)
  const pending = [form.openCreate(), form.openCreate()]
  assert.equal(reads.length, 1)
  await form.closeAgentModal()
  reads[0].resolve({ backends: [{ backend_id: 'first', can_create: true }] })
  await Promise.all(pending)
  assert.equal(form.showAgentModal.value, false)
  await form.openCreate()
  assert.equal(form.agentForm.backend_id, 'first')
  await refreshProfile(currentServer, user, { department_id: 2 })
  const stale = form.openCreate()
  await refreshProfile(currentServer, user, { department_id: 3 })
  const retryable = form.openCreate()
  reads[1].resolve({ backends: [{ backend_id: 'stale', can_create: true }] })
  reads[2].reject(new Error('请求失败'))
  await Promise.all([stale, retryable])
  assert.equal(form.showAgentModal.value, false)
  assert.deepEqual(errors, ['请求失败'])
  const retry = form.openCreate()
  reads[3].resolve({ backends: [{ backend_id: 'disabled' }, { backend_id: 'last', can_create: true }] })
  await retry
  assert.equal(form.agentForm.backend_id, 'last')
  assert.equal(form.showAgentModal.value, true)
})

test('管理员创建 Agent 默认个人使用，切换团队共享设置权限范围', async () => {
  const { form } = await setupForm({})
  await form.openCreate()
  form.agentForm.name = '资料助手'
  assert.equal(Boolean(form.canEditAgentShareConfig.value), true)
  assert.equal(form.buildAgentPayload().visibility, 'private')
  assert.equal('share_config' in form.buildAgentPayload(), false)
  form.agentForm.visibility = 'shared'
  assert.deepEqual(form.buildAgentPayload().share_config.read_scope, { access_level: 'global', department_ids: [], user_uids: [] })
  assert.equal(form.buildAgentPayload().visibility, 'shared')
  assert.equal(form.buildAgentPayload().share_config.read_scope.access_level, 'global')
  await form.toggleCreateAdvanced()
  await form.toggleCreateAdvanced()
  assert.equal(form.isAgentShared.value, true)
  form.agentForm.visibility = 'private'
  assert.equal('share_config' in form.buildAgentPayload(), false)
  form.agentForm.visibility = 'shared'
  assert.equal(form.buildAgentPayload().share_config.read_scope.access_level, 'global')
  await form.openCreate()
  assert.equal(form.buildAgentPayload().visibility, 'private')
  assert.equal('share_config' in form.buildAgentPayload(), false)
})

test('管理员将已有私有 Agent 共享，脏状态与保存都使用原定义', async () => {
  const { form, writes } = await setupForm({
    id: 92, agent_id: 'owned-private', name: '私有助手', backend_id: 'ChatbotAgent',
    visibility: 'private', can_manage: true, can_share: true,
    share_config: { version: 2, read_scope: null, manage_scope: null }
  })
  await form.openEdit('owned-private')
  assert.equal(form.agentShareConfig.value.read_scope.access_level, 'user')
  assert.equal(form.hasProfileChanges.value, false)
  assert.equal('visibility' in form.buildAgentPayload(), false)
  assert.equal('share_config' in form.buildAgentPayload(), false)
  form.agentForm.visibility = 'shared'
  assert.equal(form.hasProfileChanges.value, true)
  assert.deepEqual(form.buildAgentPayload().share_config.read_scope.user_uids, ['admin'])
  form.agentForm.visibility = 'private'
  assert.equal(form.hasProfileChanges.value, false)
  form.agentForm.visibility = 'shared'
  await form.saveAgent()
  assert.equal(writes[0].slug, 'owned-private')
  assert.equal(writes[0].payload.visibility, 'shared')
  assert.equal(writes[0].payload.share_config.version, 2)
})

test('已有共享定义只编辑共享范围，普通用户创建始终不发送授权', async () => {
  const { form } = await setupForm({
    agent_id: 'shared', name: '共享助手', backend_id: 'ChatbotAgent',
    visibility: 'shared', can_manage: true, can_share: true,
    share_config: { version: 2, read_scope: { access_level: 'global' }, manage_scope: null }
  })
  await form.openEdit('shared')
  assert.equal(form.canToggleAgentSharing.value, false)
  assert.equal('visibility' in form.buildAgentPayload(), false)
  const { form: privateForm } = await setupForm({}, false)
  await privateForm.openCreate()
  assert.equal(Boolean(privateForm.canEditAgentShareConfig.value), false)
  assert.equal(privateForm.buildAgentPayload().visibility, 'private')
  assert.equal('share_config' in privateForm.buildAgentPayload(), false)
})

test('编辑专属 Skill 保留未保存 Agent 配置，忙碌时不跳转，保存后才离开', async () => {
  const { form, navigations } = await setupForm({
    id: 237, agent_id: 'guide-agent', name: '资料整理助手', backend_id: 'ChatbotAgent',
    visibility: 'private', can_manage: true, can_share: false, can_run: true,
    config_json: { context: { system_prompt: '已保存' } }
  })
  await form.openEdit({ agent_id: 'guide-agent' })
  const route = { name: 'ExtensionSkillDetail', params: { slug: 'self-guide' } }
  form.agentForm.name = '未保存名称'
  await form.navigateToSkill(route)
  assert.equal(form.showAgentModal.value, true)
  assert.equal(form.agentForm.name, '未保存名称')
  assert.deepEqual(navigations, [])
  form.agentForm.name = '资料整理助手'
  form.runtimeConfig.value = { system_prompt: '未保存' }
  await form.navigateToSkill(route)
  assert.deepEqual(navigations, [])
  form.runtimeConfig.value = { system_prompt: '已保存' }
  form.saving.value = true
  await form.navigateToSkill(route)
  assert.deepEqual(navigations, [])
  form.saving.value = false
  form.agentIconUploading.value = true
  await form.navigateToSkill(route)
  assert.deepEqual(navigations, [])
  form.agentIconUploading.value = false
  await form.navigateToSkill(route)
  assert.deepEqual(navigations, [route])
  assert.equal(form.showAgentModal.value, false)
})

test('编辑另一个智能体保留对话选择，保存仅提交编辑差异并采用服务端回执', async (t) => {
  const chatAgent = { agent_id: 'chat-agent', can_run: true, config_json: { context: { model: 'chat-model' } } }
  const editedAgent = {
    agent_id: 'edited-agent', name: '编辑对象', visibility: 'private', can_manage: true, can_run: true,
    config_json: { context: { model: 'old-model', skills: ['original'], preload_skills: null, knowledges: [] } },
    configurable_items: {
      preload_skills: { kind: 'skills', default: null, x_oap_ui_config: { default: [] } }
    }
  }
  const { form, store, writes, deps } = await setupForm(editedAgent, true, { inline: true })
  store.agentDetails[chatAgent.agent_id] = chatAgent
  await store.selectAgent(chatAgent.agent_id)
  await form.openEdit(editedAgent.agent_id)
  assert.equal(store.selectedAgentId, chatAgent.agent_id, '打开编辑器不改变新对话选择')
  assert.deepEqual(form.runtimeConfig.value.preload_skills, [])
  form.runtimeConfig.value = { model: 'discarded-model' }
  assert.equal(store.agentDetails[editedAgent.agent_id].config_json.context.model, 'old-model')
  t.mock.method(Modal, 'confirm', ({ onOk }) => onOk())
  assert.equal(await form.closeAgentModal(), true)
  assert.equal(store.selectedAgentId, chatAgent.agent_id)
  await form.openEdit(editedAgent.agent_id)
  assert.equal(form.runtimeConfig.value.model, 'old-model')

  form.runtimeConfig.value = { model: 'new-model' }
  const update = deps.agentApi.updateAgent
  deps.agentApi.updateAgent = async (slug, payload) => {
    const { agent } = await update(slug, payload)
    return { agent: { ...agent, config_json: { context: {
      ...editedAgent.config_json.context, ...payload.config_json.context, skills: ['original', 'concurrent']
    } } } }
  }
  await form.saveAgent()
  assert.equal(writes[0].slug, editedAgent.agent_id)
  assert.deepEqual(writes[0].payload.config_json.context, { model: 'new-model' })
  assert.deepEqual(form.runtimeConfig.value.skills, ['original', 'concurrent'])
  assert.equal(form.hasAnyUnsavedChanges.value, false)
  assert.equal(store.selectedAgentId, chatAgent.agent_id)
  assert.equal(store.selectedAgent.config_json.context.model, 'chat-model')

  form.runtimeConfig.value = { skills: [], knowledges: null }
  deps.agentApi.updateAgent = async () => { throw new Error('save rejected') }
  await form.saveAgent()
  assert.deepEqual(form.runtimeConfig.value.skills, [])
  assert.equal(form.runtimeConfig.value.knowledges, null)
  assert.deepEqual(store.agentDetails[editedAgent.agent_id].config_json.context.skills, ['original', 'concurrent'])
  assert.equal(form.hasAnyUnsavedChanges.value, true)
})

test('创建提交完整 Context 与专属 ZIP，422 保留草稿而不发送资源定义', async () => {
  const { form, writes, deps } = await setupForm({})
  await form.openCreate()
  assert.equal(form.createAdvancedOpen.value, false)
  await form.toggleCreateAdvanced()
  assert.equal(form.createConfigItems.value.mcps.options[0].key, 'ready')
  assert.deepEqual(form.createContext.value, {}, '展示默认配置不制造持久覆盖')
  const file = { name: 'guide.zip', size: 100 }
  form.beforeCreateSkillUpload(file)
  form.runtimeConfig.value = { system_prompt: '指定角色', model: 'provider:model', mcps: ['ready'], skills: [] }
  const context = { ...form.runtimeConfig.value }
  const create = deps.agentApi.createAgent
  deps.agentApi.createAgent = async () => { throw Object.assign(new Error('invalid'), { status: 422 }) }
  await form.saveAgent()
  assert.equal(form.showAgentModal.value, true)
  assert.equal(form.createSkillFile.value.name, file.name)
  assert.deepEqual(form.createContext.value, context)
  assert.equal(form.createError.value, 'invalid')
  deps.agentApi.createAgent = create
  await form.saveAgent()
  assert.equal(writes.length, 1)
  assert.equal(writes[0].file.name, 'guide.zip')
  assert.deepEqual(writes[0].payload.config_json.context, context)
  assert.equal('mcp_servers' in writes[0].payload, false)
})

test('替换身份后，迟到的创建回执不能触发打开新对话', async () => {
  const { form, store, user, events, successes, deps } = await setupForm({})
  user.applySession({ access_token: 'fixture-token', uid: 'first-user', role: 'user' })
  const create = deps.agentApi.createAgent
  const { promise, resolve } = Promise.withResolvers()
  deps.agentApi.createAgent = () => promise
  await form.openCreate()
  form.agentForm.slug = 'first-user-agent'
  const pending = form.saveAgent()
  assert.equal(form.saving.value, true)

  user.applySession({ access_token: 'fixture-token', uid: 'second-user', role: 'user' })
  assert.equal(form.showAgentModal.value, false, '隐去上一身份的编辑器')
  assert.equal(form.saving.value, true)
  resolve({ agent: { agent_id: 'first-user-agent', can_run: true } })
  await pending
  assert.deepEqual(events, [], '旧回执无法启动新对话')
  assert.deepEqual(successes, [])
  assert.equal(store.agentDetails['first-user-agent'], undefined)
  assert.equal(form.saving.value, false)

  deps.agentApi.createAgent = create
  await form.openCreate()
  form.agentForm.slug = 'second-user-agent'
  await form.saveAgent()
  assert.equal(events[0][0], 'created')
  assert.equal(events[0][1].agent_id, 'second-user-agent')
})

test('等待时不重复创建，未知结果禁止在同一草稿直接重试，明确校验失败可修正', async () => {
  const { form, writes, deps } = await setupForm({ agent_id: 'existing', name: 'Existing', can_manage: true, can_run: true })
  await form.openCreate()
  let rejectRequest
  deps.agentApi.createAgent = () => {
    writes.push('sent')
    return new Promise((_, reject) => { rejectRequest = reject })
  }
  const request = form.saveAgent()
  await form.saveAgent()
  assert.equal(writes.length, 1)
  rejectRequest(Object.assign(new Error('invalid'), { status: 422 }))
  await request
  assert.equal(form.createOutcomeUnknown.value, false)
  assert.equal(form.showAgentModal.value, true)
  deps.agentApi.createAgent = async () => {
    writes.push('sent')
    throw new TypeError('connection lost')
  }
  await form.saveAgent()
  assert.equal(form.createOutcomeUnknown.value, true)
  const advancedBefore = form.createAdvancedOpen.value
  await form.toggleCreateAdvanced()
  assert.equal(form.createAdvancedOpen.value, advancedBefore)
  form.openMcpCreate()
  await form.beforeSharedSkillUpload({ name: 'shared.zip', size: 100 })
  assert.equal(form.mcpCreateOpen.value, false)
  assert.equal(form.sharedSkillOpen.value, false)
  await form.saveAgent()
  assert.equal(writes.length, 2)
  await form.closeAgentModal()
  await form.openEdit({ agent_id: 'existing' })
  form.agentForm.name = 'Updated existing'
  await form.saveAgent()
  assert.equal(writes[2].slug, 'existing')
  assert.equal(writes[2].payload.name, 'Updated existing')
})

test('基本信息与高级配置共用一份草稿，等待时不能切换，返回后可直接创建', async () => {
  const { form, writes } = await setupForm({})
  await form.openCreate()
  form.agentForm.name = '资料助手'
  form.beforeCreateSkillUpload({ name: 'guide.zip', size: 100 })
  await form.toggleCreateAdvanced()
  form.agentForm.slug = 'research-assistant'
  form.runtimeConfig.value = { system_prompt: '整理资料', mcps: [] }
  form.saving.value = true
  await form.toggleCreateAdvanced()
  assert.equal(form.createAdvancedOpen.value, true)
  form.saving.value = false
  await form.toggleCreateAdvanced()
  assert.equal(form.createAdvancedOpen.value, false)
  assert.equal(form.agentForm.name, '资料助手')
  assert.equal(form.createSkillFile.value.name, 'guide.zip')
  assert.deepEqual(form.createContext.value, { system_prompt: '整理资料', mcps: [] })
  await form.saveAgent()
  assert.equal(writes[0].file.name, 'guide.zip')
  assert.equal(writes[0].payload.slug, 'research-assistant')
  assert.equal(writes[0].payload.config_json.context.system_prompt, '整理资料')
})

for (const invalid of ['name', 'share']) {
  test(`高级区域的${invalid}校验返回基本区域并聚焦`, async () => {
    const { form, writes } = await setupForm({})
    await form.openCreate()
    form.agentForm.name = invalid === 'name' ? ' ' : '资料助手'
    if (invalid === 'share') form.agentForm.visibility = 'shared'
    await form.toggleCreateAdvanced()
    let focused = false
    const target = { focus() { focused = true } }
    if (invalid === 'name') form.agentNameInputRef.value = target
    else {
      form.shareConfigHeadingRef.value = target
      form.agentShareConfigFormRef.value = { validate: () => ({ valid: false, message: '请选择共享范围' }) }
    }
    form.runtimeConfig.value = { system_prompt: '保留草稿' }
    await form.saveAgent()
    assert.equal(form.createAdvancedOpen.value, false)
    assert.equal(focused, true)
    assert.deepEqual(form.createContext.value, { system_prompt: '保留草稿' })
    assert.deepEqual(writes, [])
  })
}

test('创建 ZIP 后缀和预算在上传前拒绝，普通用户不提交导入配置', async () => {
  const { form, errors } = await setupForm({}, false)
  await form.openCreate()
  form.beforeCreateSkillUpload({ name: 'bad.md', size: 1 })
  form.beforeCreateSkillUpload({ name: 'big.zip', size: 10 * 1024 * 1024 + 1 })
  assert.equal(form.createSkillFile.value, null)
  assert.equal(errors.length, 2)
  assert.equal('mcp_servers' in form.buildAgentPayload(), false)
})

for (const outcome of ['pending', 'unknown', 'invalid']) {
  const description = { pending: '等待中的', unknown: '结果不明的', invalid: '校验失败后的' }[outcome]
  test(`旧编辑请求不能覆盖${description}创建草稿`, async () => {
    const detail = { agent_id: 'existing', name: 'Existing', can_manage: true, can_run: true }
    const { form, deps } = await setupForm(detail)
    const detailReads = []
    deps.agentApi.getAgentDetail = () => new Promise((resolve) => detailReads.push(resolve))
    const opens = [form.openEdit('existing')]
    await form.openCreate()
    form.agentForm.name = 'Creation draft'
    form.agentForm.slug = 'creation-draft'
    form.beforeCreateSkillUpload({ name: 'draft.zip', size: 100 })
    let rejectCreation
    deps.agentApi.createAgent = () => new Promise((_, reject) => { rejectCreation = reject })
    const request = form.saveAgent()
    try {
      await form.openCreate()
      opens.push(form.openEdit('another'))
      assert.equal(form.agentForm.name, 'Creation draft')
      assert.equal(detailReads.length, 1)
      if (outcome !== 'pending') {
        rejectCreation(outcome === 'unknown'
          ? new TypeError('connection lost')
          : Object.assign(new Error('invalid'), { status: 422 }))
        await request
      }
      if (outcome === 'unknown') {
        await form.openCreate()
        opens.push(form.openEdit('another'))
        assert.equal(detailReads.length, 1)
      }
      detailReads[0](detail)
      await opens[0]
      assert.equal(form.editingAgentId.value, null)
      assert.equal(form.agentForm.name, 'Creation draft')
      assert.equal(form.createSkillFile.value.name, 'draft.zip')
      assert.equal(form.createOutcomeUnknown.value, outcome === 'unknown')
      assert.equal(form.showAgentModal.value, true)
    } finally {
      for (const resolve of detailReads) resolve(detail)
      rejectCreation(Object.assign(new Error('invalid'), { status: 422 }))
      await Promise.allSettled([...opens, request])
    }
  })
}

test('独立 MCP 创建阻止父提交，成功选择后确认放弃 Agent 不发送创建请求', async (t) => {
  t.mock.method(Modal, 'confirm', ({ onOk }) => onOk())
  const { form, writes } = await setupForm({})
  await form.openCreate()
  await form.toggleCreateAdvanced()
  form.runtimeConfig.value = { mcps: ['ready'], system_prompt: '保留草稿' }
  form.openMcpCreate()
  assert.equal(form.mcpCreateOpen.value, true)
  await form.saveAgent()
  await form.closeAgentModal()
  assert.equal(form.showAgentModal.value, true)
  assert.deepEqual(writes, [])
  form.mcpCreateOpen.value = false
  await form.handleMcpCreated({ slug: 'new-server' })
  assert.deepEqual(form.runtimeConfig.value, { mcps: ['ready', 'new-server'], system_prompt: '保留草稿' })
  await form.closeAgentModal()
  assert.deepEqual(writes, [])
})

test('新资源不把全部模式缩成一个标识，共享 Skill 使用独立共享安装草稿', async () => {
  const { form } = await setupForm({})
  await form.openCreate()
  await form.toggleCreateAdvanced()
  form.runtimeConfig.value = { mcps: 'all', skills: [] }
  await form.handleMcpCreated({ slug: 'new-server' })
  assert.equal(form.runtimeConfig.value.mcps, 'all')
  await form.beforeSharedSkillUpload({ name: 'shared.zip', size: 100 })
  assert.equal(form.sharedSkillOpen.value, true)
  assert.equal(form.sharedSkillFlow.value.drafts[0].draft_id, 'draft')
  await form.handleSharedSkillCreated({ slugs: ['shared-guide'] })
  assert.deepEqual(form.runtimeConfig.value.skills, ['shared-guide'])
  assert.equal(form.createSkillFile.value, null, '共享安装不占用专属包')
})

test('普通用户没有资源创建快捷入口，管理跳转不会丢失创建 Context', async () => {
  const { form, writes, navigations } = await setupForm({}, false)
  await form.openCreate()
  assert.deepEqual(form.creatableResourceKinds.value, [])
  form.openMcpCreate()
  assert.equal(form.mcpCreateOpen.value, false)
  await form.beforeSharedSkillUpload({ name: 'shared.zip', size: 100 })
  assert.equal(form.sharedSkillOpen.value, false)
  form.runtimeConfig.value = { system_prompt: '创建草稿' }
  await form.manageRuntimeResource('skills')
  assert.deepEqual(form.runtimeConfig.value, { system_prompt: '创建草稿' })
  assert.deepEqual(navigations, [])
  assert.deepEqual(writes, [])
})

test('切换后端与确认放弃后重新打开，旧 Schema 响应不能覆盖当前草稿', async (t) => {
  t.mock.method(Modal, 'confirm', ({ onOk }) => onOk())
  const { form, deps } = await setupForm({})
  const reads = []
  deps.agentApi.getAgentBackendDetail = (backend) => new Promise((resolve) => reads.push({ backend, resolve }))
  await form.openCreate()
  const first = form.toggleCreateAdvanced()
  form.runtimeConfig.value = { system_prompt: '旧后端草稿' }
  form.agentForm.backend_id = 'AnotherTestBackend'
  await nextTick()
  assert.deepEqual(form.createContext.value, {})
  assert.equal(reads.length, 2)
  reads[1].resolve({ configurable_items: { current: { type: 'str' } } })
  await nextTick()
  form.runtimeConfig.value = { current: '保留' }
  reads[0].resolve({ configurable_items: { stale: { type: 'str' } } })
  await first
  assert.deepEqual(Object.keys(form.createConfigItems.value), ['current'])
  assert.deepEqual(form.createContext.value, { current: '保留' })
  const pending = form.loadCreateConfig()
  await form.closeAgentModal()
  assert.equal(form.createConfigLoading.value, false)
  await form.openCreate()
  reads[2].resolve({ configurable_items: { closed: { type: 'str' } } })
  await pending
  assert.deepEqual(form.createConfigItems.value, {})
  assert.deepEqual(form.createContext.value, {})
})

test('专属 Skill 写入期间不能提交 Agent、上传头像或离开弹窗', async (t) => {
  const detail = { agent_id: 'bound-parent', name: '指南', backend_id: 'ChatbotAgent', visibility: 'private', can_manage: true }
  const { form, store, writes, navigations, routeGuards, deps } = await setupForm(detail)
  await form.openEdit(detail)
  form.agentForm.name = '修改名称'
  let rejectUpload
  deps.agentApi.uploadAgentBoundSkill = () => new Promise((_, reject) => { rejectUpload = reject })
  const { panel } = await setupBoundPanel(form)
  const pending = panel.upload({ name: 'guide.zip' })
  assert.equal(form.boundSkillSaving.value, true)
  assert.equal(routeGuards[0](), false, '浏览器返回也不能卸载上传组件')
  const { userApi } = await currentServer.ssrLoadModule('/src/apis/user_api.js')
  const uploadImage = t.mock.method(userApi, 'uploadImage', async () => ({ image_url: '/fixture.png' }))
  assert.equal(form.beforeAgentIconUpload({ type: 'image/png', size: 64 }), false)
  assert.equal(uploadImage.mock.callCount(), 0, 'Skill 写入期间不能发起头像上传')
  await form.closeAgentModal()
  await form.saveAgent()
  await form.openCreate()
  await form.openEdit({ agent_id: 'other' })
  await form.navigateToSkill({ name: 'ExtensionSkillDetail' })
  assert.equal(form.showAgentModal.value, true)
  assert.equal(form.editingAgentId.value, 'bound-parent')
  assert.deepEqual(writes, [])
  assert.deepEqual(navigations, [])
  assert.equal(store.selectedAgentId, null)
  rejectUpload(new Error('替换失败'))
  await pending
  assert.equal(form.boundSkillSaving.value, false)
  assert.equal(routeGuards[0](), true)
  await form.saveAgent()
  assert.equal(writes.length, 1)
  assert.equal(writes[0].payload.name, '修改名称')
  assert.equal(form.showAgentModal.value, false)
})

test('部门变化关闭旧编辑页，保存回执只解除忙碌状态，不能再提交旧草稿', async () => {
  const detail = { agent_id: 'original', name: '原智能体', visibility: 'private', can_manage: true }
  const { form, user, deps, successes, writes } = await setupForm(detail, true, { inline: true })
  await form.openEdit(detail)
  form.agentForm.name = '提交中的修改'
  const pending = Promise.withResolvers()
  deps.agentApi.updateAgent = () => pending.promise
  const saving = form.saveAgent()
  assert.equal(form.saving.value, true)
  await refreshProfile(currentServer, user, { department_id: 2 })
  assert.equal(form.showAgentModal.value, false)
  assert.equal(form.inlineAgentId.value, '')
  await form.openCreate()
  assert.equal(form.showAgentModal.value, false)
  pending.resolve({ agent: detail })
  await saving
  assert.equal(form.saving.value, false)
  assert.deepEqual(successes, [])
  await form.saveAgent()
  assert.deepEqual(writes, [])
  await form.openCreate()
  assert.equal(form.showAgentModal.value, true)
  assert.notEqual(form.agentForm.name, '提交中的修改')
})

test('专属 Skill 上传期间切换部门，关闭旧面板但保持写锁，完成后不回读旧绑定', async () => {
  const detail = { agent_id: 'bound-parent', name: '专属指南', visibility: 'private', can_manage: true }
  const { form, user, deps, successes } = await setupForm(detail)
  await form.openEdit(detail)
  const pending = Promise.withResolvers()
  let reads = 0
  deps.agentApi.getAgentBoundSkill = async () => {
    reads += 1
    return { skill: null }
  }
  deps.agentApi.uploadAgentBoundSkill = () => pending.promise
  const { panel, unmount } = await setupBoundPanel(form)
  await nextTick()
  const uploading = panel.upload({ name: 'old.zip' })
  await refreshProfile(currentServer, user, { department_id: 2 })
  unmount()
  await form.openEdit(detail)
  assert.equal(form.boundSkillSaving.value, true)
  assert.equal(form.showAgentModal.value, false)
  pending.resolve({})
  await uploading
  assert.equal(reads, 1)
  assert.deepEqual(successes, [])
  assert.equal(form.boundSkillSaving.value, false)
  await form.openEdit(detail)
  assert.equal(form.showAgentModal.value, true)
})

test('创建请求与独立资源忙碌时路由不能离开，结束后恢复', async () => {
  const { form, routeGuards } = await setupForm(null)
  await form.openCreate()
  for (const state of ['saving', 'agentIconUploading', 'mcpCreateOpen', 'sharedSkillPreparing', 'sharedSkillOpen']) {
    form[state].value = true
    assert.equal(routeGuards[0](), false, state)
    form[state].value = false
    assert.equal(routeGuards[0](), true, state)
  }
})

test('退出登录不等待共享 Skill 解析，返回的草稿不会重开弹窗', async () => {
  const { form, user, deps, routeGuards } = await setupForm({})
  user.applySession({ access_token: 'fixture-token', uid: 'admin', role: 'superadmin' })
  const { promise, resolve } = Promise.withResolvers()
  deps.skillApi.prepareSkillUpload = () => promise
  const loginRoute = { name: 'login' }

  await form.openCreate()
  const pending = form.beforeSharedSkillUpload({ name: 'guide.zip', size: 100 })
  assert.equal(form.sharedSkillPreparing.value, true)
  assert.equal(routeGuards[0](loginRoute), false)
  user.logout()
  assert.equal(routeGuards[0](loginRoute), true)
  assert.equal(form.showAgentModal.value, false)
  resolve({ data: { draft_id: 'guide' } })
  await pending
  assert.equal(form.sharedSkillOpen.value, false)
  assert.equal(form.sharedSkillFlow.value, null)
})
