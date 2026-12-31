import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { message, Modal } from 'ant-design-vue'
import { createSSRApp, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { mountWorkspaceView } from '../helpers/workspaceView.js'
import { normalizePreviewResponse } from '../../src/shared/lib/file_preview.js'

test('截断的个人文件只读，连续保存完整正文时各自带上读取和保存所得的版本', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  t.mock.method(message, 'warning', () => {})
  t.mock.method(message, 'success', () => {})
  boundary.normalizePreviewResponse = normalizePreviewResponse
  const save = t.mock.method(boundary, 'saveWorkspaceFileContent', async () => ({ revision: 'v2' }))
  const entry = { path: '/报告.md', name: '报告.md' }
  const content = '文'.repeat(249998) + '\r\n'
  const open = async (params) => {
    boundary.openWorkspaceFile = async () => Response.json({ content, preview_type: 'markdown', ...params })
    await state.loadWorkspacePreview(entry)
    return state.previewEditable.value
  }
  assert.equal(await open({ truncated: true }), false)
  await state.handleSavePreviewFile('不完整的正文')
  assert.equal(save.mock.callCount(), 0)
  assert.equal(await open({ truncated: false }), false)
  assert.equal(await open({ truncated: false, revision: 'v1' }), true)
  const changed = '改' + content.slice(1)
  // 浏览器从 textarea 读出的换行是 LF。
  await state.handleSavePreviewFile(changed.replace('\r\n', '\n'))
  await state.handleSavePreviewFile(content.replace('\r\n', '\n'))
  assert.deepEqual(save.mock.calls.map(call => call.arguments), [
    [entry.path, changed, 'v1'],
    [entry.path, content, 'v2']
  ])
  save.mock.mockImplementationOnce(async () => ({ revision: null }))
  await state.handleSavePreviewFile('增' + content.replace('\r\n', '\n'))
  assert.equal(state.previewFile.value.content, '增' + content)
  assert.equal(state.previewEditable.value, false)
  await state.handleSavePreviewFile('旧版本')
  assert.equal(save.mock.callCount(), 3)
})

test('编辑保留 UTF-8 签名、CR 行尾和用户修改的末行换行', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  t.mock.method(message, 'success', () => {})
  const content = '\uFEFF标题\r重复\r重复\r末行\r'
  boundary.normalizePreviewResponse = normalizePreviewResponse
  boundary.openWorkspaceFile = async () => Response.json({
    content, preview_type: 'text', truncated: false, revision: 'v1'
  })
  const save = t.mock.method(boundary, 'saveWorkspaceFileContent', async () => ({ revision: 'v2' }))
  await state.loadWorkspacePreview({ path: '/报告.txt', name: '报告.txt' })
  assert.equal(state.displayedPreviewFile.value.content, '标题\n重复\n重复\n末行\n')
  const draft = '报告\n替换\n重复\n结尾\n'
  await state.handleSavePreviewFile(draft)
  assert.equal(save.mock.calls[0].arguments[1], '\uFEFF报告\r替换\r重复\r结尾\r')
  assert.equal(state.displayedPreviewFile.value.content, draft)
  await state.handleSavePreviewFile(draft.slice(0, -1))
  assert.equal(save.mock.calls[1].arguments[1], '\uFEFF报告\r替换\r重复\r结尾')
})

/** 通过真实页面模板读取主区域，子组件只标记页面放置的位置。 */
async function mainRegion(component, state) {
  const app = createSSRApp({ ...component, setup: () => state })
  app.config.warnHandler = () => {}
  const html = await renderToString(app)
  return html.match(/<section\b[^>]*class="sidebar-page-content"[^>]*>([\s\S]*?)<\/section>/)[1]
}

test('概览文件在主区域预览，关闭返回概览，重新打开按用户操作记录', async (t) => {
  const { state, component, boundary } = await mountWorkspaceView(t)
  const entry = { path: '/agents/MEMORY.md', name: 'MEMORY.md' }
  const opened = []
  boundary.openWorkspaceFile = async path => { opened.push(path); return {} }
  const before = await mainRegion(component, state)
  assert.match(before, /data-child="WorkspaceOverview"/)
  assert.doesNotMatch(before, /WorkspacePreviewPane/)
  await state.loadWorkspacePreview(entry)
  const reading = await mainRegion(component, state)
  assert.match(reading, /WorkspaceOverview"[^>]*display:none/)
  assert.match(reading, /data-child="WorkspacePreviewPane"/)
  assert.doesNotMatch(reading, /WorkspaceFileList/)
  await state.returnFromPreview()
  assert.equal(await mainRegion(component, state), before)
  assert.deepEqual(opened, [entry.path])
})

test('个人空间保留预览时，仅在文件区可见时激活播放器', async (t) => {
  const { state, component, route } = await mountWorkspaceView(t)
  await state.loadWorkspacePreview({ path: '/tone.mp3', name: 'tone.mp3' })
  const preview = () => mainRegion(component, state)
  assert.match(await preview(), /data-child="WorkspacePreviewPane"[^>]*active="true"/)

  route.query = { tab: 'devices' }
  assert.match(await preview(), /data-child="WorkspacePreviewPane"[^>]*active="false"/)

  route.query = {}
  assert.match(await preview(), /data-child="WorkspacePreviewPane"[^>]*active="true"/)

  route.name = 'AgentComp'
  assert.match(await preview(), /data-child="WorkspacePreviewPane"[^>]*active="false"/)
})

test('刷新个人文件内容不推进访问时间，离开后异步响应不能覆盖新位置', async (t) => {
  const { state, boundary, instance } = await mountWorkspaceView(t)
  const path = '/agents/MEMORY.md'
  let userOpens = 0
  let refreshReads = 0
  boundary.openWorkspaceFile = async () => { userOpens++; return {} }
  boundary.getWorkspaceFileContent = async () => { refreshReads++; return {} }
  await state.openFileByPath(path)
  for (const hook of instance.a || []) await hook()
  assert.equal(refreshReads, 1)
  assert.equal(userOpens, 1)

  const pending = Promise.withResolvers()
  boundary.openWorkspaceFile = () => pending.promise
  const reading = state.loadWorkspacePreview({ path, name: 'MEMORY.md' })
  state.selectOverview()
  pending.resolve({})
  await reading
  assert.equal(state.activeSourceKey.value, 'overview')
  assert.equal(state.previewFile.value, null)
})

test('换账号后旧保存回执不能释放新操作或覆盖同名文件', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  const success = t.mock.method(message, 'success', () => {})
  const entry = { path: '/note.md', name: 'note.md' }
  boundary.normalizePreviewResponse = async () => ({ ...entry, status: 'ready', content: '原文', revision: 'v1' })
  const old = Promise.withResolvers()
  const current = Promise.withResolvers()
  boundary.saveWorkspaceFileContent = () => old.promise
  await state.loadWorkspacePreview(entry)
  const first = state.handleSavePreviewFile('旧稿')

  boundary.user.sessionRevision++
  boundary.saveWorkspaceFileContent = () => current.promise
  await state.loadWorkspacePreview(entry)
  const second = state.handleSavePreviewFile('新稿')
  old.resolve({ revision: 'old' })
  await first
  assert.equal(state.savingPreviewFile.value, true)
  assert.equal(state.previewFile.value.content, '原文')
  assert.equal(success.mock.callCount(), 0)

  current.resolve({ revision: 'new' })
  await second
  assert.equal(state.savingPreviewFile.value, false)
  assert.equal(state.previewFile.value.content, '新稿')
  assert.equal(success.mock.callCount(), 1)
})

test('晚返回的目录请求不能覆盖当前目录', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  const oldFolder = Promise.withResolvers()
  boundary.getWorkspaceTree = path => path === '/first' ? oldFolder.promise : Promise.resolve({ entries: [{ name: 'new.md' }] })
  const old = state.selectWorkspacePath('/first')
  await state.selectWorkspacePath('/second')
  oldFolder.resolve({ entries: [{ name: 'old.md' }] })
  await old
  assert.equal(state.currentPath.value, '/second')
  assert.deepEqual(state.entries.value.map(entry => entry.name), ['new.md'])
})

test('换账号或卸载页面会关闭删除确认，旧回调不能删除同名文件，新确认仍可批量删除', async (t) => {
  const { state, boundary, unmount } = await mountWorkspaceView(t)
  const dialogs = []
  t.mock.method(Modal, 'confirm', (options) => {
    const dialog = { ...options, destroy: t.mock.fn() }
    dialogs.push(dialog)
    return dialog
  })
  const remove = t.mock.method(boundary, 'deleteWorkspacePath')
  const success = t.mock.method(message, 'success', () => {})
  const files = ['a.txt', 'b.txt'].map(name => ({ name, path: '/' + name }))
  state.confirmDeleteEntries(files)
  boundary.user.sessionRevision++
  await dialogs[0].onOk()
  assert.equal(remove.mock.callCount(), 0)
  assert.equal(dialogs[0].destroy.mock.callCount(), 1)

  state.confirmDeleteEntries(files)
  dialogs[0].afterClose()
  const deleting = dialogs[1].onOk()
  dialogs[1].afterClose()
  await deleting
  assert.deepEqual(remove.mock.calls.map(call => call.arguments[0]), ['/a.txt', '/b.txt'])
  assert.deepEqual(state.deletingPaths.value, [])
  state.confirmDeleteEntries([files[0]])
  unmount()
  await dialogs[2].onOk()
  assert.equal(dialogs[2].destroy.mock.callCount(), 1)
  assert.equal(remove.mock.callCount(), 2)
  assert.equal(success.mock.callCount(), 1)
})

test('删除个人目录期间进入它的子目录，成功后关闭预览并回到原父目录', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  t.mock.method(message, 'success', () => {})
  const folder = { name: '旧版', path: '/资料/旧版', is_dir: true }
  const file = { name: 'note.md', path: '/资料/旧版/附件/note.md' }
  const remove = Promise.withResolvers()
  boundary.deleteWorkspacePath = () => remove.promise
  boundary.getWorkspaceTree = async () => ({ entries: [folder] })
  await state.selectWorkspacePath('/资料')
  const deleting = state.deleteEntries([folder])
  boundary.getWorkspaceTree = async path => ({ entries: path === '/资料' ? [] : [file] })
  await state.selectWorkspacePath('/资料/旧版/附件')
  await state.handleSelectEntry(file)
  remove.resolve()
  await deleting

  assert.equal(state.currentPath.value, '/资料')
  assert.deepEqual(state.entries.value, [])
  assert.equal(state.previewFile.value, null)
})

test('重新登录后进入同名目录，旧搜索请求不能打开新会话的文件', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  const file = { name: 'note.md', path: '/资料/note.md' }
  const earlier = Promise.withResolvers()
  boundary.getWorkspaceTree = () => earlier.promise
  const open = t.mock.method(boundary, 'openWorkspaceFile')
  const opening = state.openFileByPath(file.path)
  boundary.user.sessionRevision++
  boundary.getWorkspaceTree = async () => ({ entries: [file] })
  await state.selectWorkspacePath('/资料')
  earlier.resolve({ entries: [file] })
  await opening
  assert.equal(open.mock.callCount(), 0)
  assert.equal(state.previewFile.value, null)
})

test('个人文件删除完成时已切到知识库，保留知识库列表和同路径预览', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  t.mock.method(message, 'success', () => {})
  const personal = { name: 'note.md', path: '/note.md' }
  const kb = { kb_id: 'shared', name: '共享资料' }
  const file = { ...personal, source: 'knowledge', kb_id: kb.kb_id, file_id: 'doc' }
  boundary.getAccessibleKnowledgeBases = async () => ({ knowledge_bases: [kb] })
  boundary.getWorkspaceKnowledgeTree = async () => ({ entries: [file], total: 1 })
  const remove = Promise.withResolvers()
  boundary.deleteWorkspacePath = () => remove.promise
  await state.loadKnowledgeBases()
  await state.selectWorkspacePath('/')
  const deleting = state.deleteEntries([personal])
  await state.selectKnowledgeBase(kb)
  await state.handleSelectEntry(file)
  remove.resolve()
  await deleting
  assert.deepEqual(state.entries.value, [file])
  assert.equal(state.selectedEntry.value.file_id, 'doc')
  assert.deepEqual(state.deletingPaths.value, [])
})

test('概览预览重新激活按原资源身份刷新，个人文件只记录主动打开，晚返回的刷新不覆盖其他文件', async (t) => {
  const { state, boundary, instance } = await mountWorkspaceView(t)
  const entry = { name: 'report.md', path: '/report.md' }
  const reads = []
  boundary.normalizePreviewResponse = async (content, entry) => ({ ...entry, content })
  boundary.openWorkspaceFile = async path => { reads.push(['open', path]); return '个人初版' }
  boundary.getWorkspaceFileContent = async path => { reads.push(['read', path]); return '个人修订' }
  const activate = () => Promise.all(instance.a.map(hook => hook()))
  await state.loadWorkspacePreview(entry)
  await activate()
  assert.equal(state.previewFile.value.content, '个人修订')
  assert.deepEqual(reads, [['open', entry.path], ['read', entry.path]])

  let report = '产物初版'
  boundary.previewThreadArtifact = async (threadId, path) => { reads.push([threadId, path]); return report }
  await state.loadArtifactPreview({ ...entry, thread_id: 'source-thread' })
  report = '产物修订'
  await activate()
  assert.equal(state.previewFile.value.content, '产物修订')
  assert.deepEqual(reads.slice(2), [['source-thread', entry.path], ['source-thread', entry.path]])
  const pending = Promise.withResolvers()
  boundary.previewThreadArtifact = () => pending.promise
  const restoring = activate()
  await state.loadWorkspacePreview(entry)
  pending.reject(new Error('原产物已删除'))
  await restoring
  assert.equal(state.previewFile.value.content, '个人初版')

  t.mock.method(message, 'error', () => {})
  t.mock.method(console, 'warn', () => {})
  boundary.getWorkspaceFileContent = () => Promise.reject(new Error('文件已删除'))
  await activate()
  assert.equal(state.previewFile.value.status, 'error')
  assert.equal(state.previewFile.value.errorMessage, '文件已删除')
  assert.equal(state.previewFile.value.content, '')
})

test('返回个人空间时，目录和原件刷新完毕才允许编辑', async (t) => {
  const { state, instance, boundary } = await mountWorkspaceView(t)
  const file = { path: '/note.txt', name: 'note.txt' }
  await state.selectWorkspacePath('/')
  boundary.normalizePreviewResponse = async revision => ({ status: 'ready', content: '原件', revision })
  boundary.openWorkspaceFile = async () => 'v1'
  boundary.getWorkspaceFileContent = async () => 'v2'
  await state.loadWorkspacePreview(file)
  assert.equal(state.previewEditable.value, true)
  const directory = Promise.withResolvers()
  boundary.getWorkspaceTree = () => directory.promise
  const activated = Promise.all(instance.a.map(hook => hook()))
  assert.equal(state.previewEditable.value, false)
  directory.resolve({ entries: [file] })
  await activated
  assert.equal(state.previewEditable.value, true)
  assert.equal(state.previewFile.value.revision, 'v2')
})

test('从其他模块通过全局搜索进入已缓存的个人空间，只加载一次目录并消费文件参数', async (t) => {
  const { state, route, replacements, instance, boundary } = await mountWorkspaceView(t)
  const path = '/agents/MEMORY.md'
  const directory = Promise.withResolvers()
  const requests = []
  boundary.getWorkspaceTree = folder => { requests.push(['tree', folder]); return directory.promise }
  boundary.openWorkspaceFile = async path => { requests.push(['open', path]); return {} }
  route.path = '/agent'
  route.name = 'AgentComp'
  await nextTick()
  route.query = { open: path, other: 'keep' }
  route.path = '/workspace'
  route.name = 'WorkspaceComp'
  await nextTick()
  const activated = Promise.all(instance.a.map(hook => hook()))
  assert.deepEqual(requests, [['tree', '/agents']])
  directory.resolve({ entries: [{ path, name: 'MEMORY.md', is_dir: false }] })
  await activated
  await setImmediate()
  assert.equal(state.selectedPreviewPath.value, path)
  assert.deepEqual(requests, [['tree', '/agents'], ['open', path]])
  assert.deepEqual(replacements, [{ query: { other: 'keep' } }])
})

test('同名 Agent 产物按来源会话读取，晚返回的内容不能覆盖当前产物', async (t) => {
  const { state, boundary } = await mountWorkspaceView(t)
  const path = '/home/user/workdir/report.md'
  const first = Promise.withResolvers()
  const calls = []
  boundary.previewThreadArtifact = (threadId, filePath) => {
    calls.push([threadId, filePath])
    return threadId === 'first' ? first.promise : Promise.resolve('第二份报告')
  }
  boundary.normalizePreviewResponse = async (content, entry) => ({ ...entry, content })
  const earlier = state.loadArtifactPreview({ thread_id: 'first', path, name: 'report.md' })
  await state.loadArtifactPreview({ thread_id: 'second', path, name: 'report.md' })
  first.resolve('第一份报告')
  await earlier
  assert.deepEqual(calls, [['first', path], ['second', path]])
  assert.equal(state.previewEditable.value, false)
  assert.equal(state.previewFile.value.content, '第二份报告')
  assert.equal(state.previewFile.value.resourceBaseUrl, '/api/v1/agents/sessions/second/artifacts/home/user/workdir/report.md')
  await state.returnFromPreview()
  assert.equal(state.activeSourceKey.value, 'overview')
})
