import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'

import {
  BROWSER_SECTION,
  FILE_TREE_SECTION,
  START_SECTION,
  WORKSPACE_TREE_SECTION,
  closeAgentPanelSection,
  shouldPollAgentPanelFilesystem,
  upsertAgentPanelSection
} from '../../src/modules/session/model/agentPanelSections.js'
import { normalizePreviewResponse } from '../../src/shared/lib/file_preview.js'
import { mountSessionWorkspace } from '../helpers/sessionWorkspace.js'

test('同一子线程重复打开时更新已有 Section 而不新增', () => {
  const section = { key: 'session:thread-1', type: 'session', threadId: 'thread-1', title: '研究员' }
  const first = upsertAgentPanelSection([FILE_TREE_SECTION], section)
  const second = upsertAgentPanelSection(first, { ...section, title: '研究助手' })
  assert.equal(second.length, 2)
  assert.equal(second[1].title, '研究助手')
})

test('侧栏按沙盒观看能力显示浏览器，打开开始页不启动 VM 或查询 aBridge 授权', async (t) => {
  const { state } = await mountSessionWorkspace(t, undefined, { root: true, stubChildren: true })
  const requests = []
  let actions = {}
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push([options.method, url])
    return Response.json({ actions })
  })
  const showsBrowser = () => state.startPanelSections.value.some((item) => item.key === BROWSER_SECTION.key)
  state.showStartPanel()
  await setImmediate()
  assert.equal(showsBrowser(), false)
  state.hideFilePanel()
  await setImmediate()
  actions = { browser_viewer: { enabled: true } }
  state.showStartPanel()
  await setImmediate()
  assert.equal(showsBrowser(), true)
  assert.deepEqual(requests, [['GET', '/api/user/sandbox'], ['GET', '/api/user/sandbox']])
})

test('浏览器入口复用唯一标签，关闭最后一个浏览器标签回到开始页', () => {
  const sections = upsertAgentPanelSection([BROWSER_SECTION], BROWSER_SECTION)
  assert.deepEqual(sections, [{ key: 'browser', type: 'browser', title: '浏览器' }])
  assert.deepEqual(closeAgentPanelSection(sections, 'browser', 'browser'), {
    sections: [START_SECTION], activeKey: 'start'
  })
})

test('关闭活动 Tab 后激活相邻项', () => {
  const sections = [
    FILE_TREE_SECTION,
    { key: 'session:a', type: 'session', threadId: 'a' },
    { key: 'session:b', type: 'session', threadId: 'b' }
  ]
  assert.deepEqual(closeAgentPanelSection(sections, 'session:a', 'session:a'), {
    sections: [sections[0], sections[2]],
    activeKey: 'session:b'
  })
})

test('关闭最后一个文件标签后回到唯一的开始页', () => {
  assert.deepEqual(closeAgentPanelSection([FILE_TREE_SECTION], FILE_TREE_SECTION.key, FILE_TREE_SECTION.key), {
    sections: [START_SECTION],
    activeKey: START_SECTION.key
  })
  assert.deepEqual(upsertAgentPanelSection([START_SECTION], START_SECTION), [START_SECTION])
})

test('normalizePreviewResponse 正确解析 JSON 预览结构而不把 raw payload 当纯文本', async () => {
  const jsonResponse = new Response(
    JSON.stringify({
      content: '{"result":42}',
      preview_type: 'text',
      supported: true,
      message: null
    }),
    {
      headers: { 'content-type': 'application/json' }
    }
  )

  const parsed = await normalizePreviewResponse(jsonResponse, {
    path: '/outputs/result.json',
    loading: true
  })

  assert.equal(parsed.content, '{"result":42}')
  assert.equal(parsed.previewType, 'text')
  assert.equal(parsed.supported, true)
  assert.equal(parsed.loading, false)
  assert.equal(parsed.status, 'ready')
})

test('normalizePreviewResponse 不支持格式时标记 status 为 unsupported', async () => {
  const binaryResponse = new Response(new Uint8Array([0, 1, 2, 3]), {
    headers: { 'content-type': 'application/octet-stream' }
  })
  globalThis.URL = globalThis.URL || {}
  globalThis.URL.createObjectURL = () => 'blob:mock-url'

  const parsed = await normalizePreviewResponse(binaryResponse, {
    path: '/outputs/data.bin'
  })

  assert.equal(parsed.status, 'unsupported')
  assert.equal(parsed.supported, false)
})

test('暂停队列仍有请求时不提交上下文压缩', async (t) => {
  const { state, runtime, agentStore, agentApi } = await mountSessionWorkspace(t, undefined, {
    threadId: 'thread', stubChildren: true
  })
  t.mock.method(agentStore, 'fetchAgentDetail', async () => ({ can_run: true }))
  await state.refreshSessionAgent('thread', 'agent')
  const thread = runtime.getThreadState('thread')
  thread.queueSnapshot = { status: 'paused' }
  thread.queuedInputs = [{ input_id: 'pending', status: 'pending' }]
  const compress = t.mock.method(agentApi, 'compressThreadContext', async () => ({ status: 'completed' }))
  assert.equal(state.agentExecutionAvailable.value, true)
  assert.equal(state.isProcessing.value, false)
  await state.handleContextCompression()
  assert.equal(compress.mock.callCount(), 0)
})

test('文件树仅在页面可见的运行期文件视图中轮询', () => {
  const base = {
    panelOpen: true,
    pageVisible: true,
    streaming: true,
    activeSection: FILE_TREE_SECTION,
    activePreview: null
  }

  assert.equal(shouldPollAgentPanelFilesystem(base), true)
  assert.equal(shouldPollAgentPanelFilesystem({ ...base, activeSection: WORKSPACE_TREE_SECTION }), false)
  assert.equal(shouldPollAgentPanelFilesystem({ ...base, panelOpen: false }), false)
  assert.equal(shouldPollAgentPanelFilesystem({ ...base, pageVisible: false }), false)
  assert.equal(shouldPollAgentPanelFilesystem({ ...base, streaming: false }), false)
  assert.equal(
    shouldPollAgentPanelFilesystem({
      ...base,
      activeSection: { type: 'file' },
      activePreview: {
        path: '/home/user/workspace/projects/abc/outputs/report.md',
        workdir: true
      }
    }),
    true
  )
  assert.equal(
    shouldPollAgentPanelFilesystem({
      ...base,
      activeSection: { type: 'file' },
      activePreview: { path: '/home/user/workspace/saved_artifacts/report.md', workdir: false }
    }),
    false
  )
})
