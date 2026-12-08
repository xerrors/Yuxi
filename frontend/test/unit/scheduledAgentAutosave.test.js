import assert from 'node:assert/strict'
import test from 'node:test'

import {
  createRetriableRequestIds,
  createScheduledAgentAutosave
} from '../../src/modules/agents/ui/scheduledAgentAutosave.js'

function deferred() {
  let resolve
  let reject
  const promise = new Promise((complete, fail) => {
    resolve = complete
    reject = fail
  })
  return { promise, reject, resolve }
}

test('立即运行失败时保留 request id，完成后才生成新请求', () => {
  let sequence = 0
  const requests = createRetriableRequestIds(() => `manual-request-${++sequence}`)

  assert.equal(requests.get('job-1'), 'manual-request-1')
  assert.equal(requests.get('job-1'), 'manual-request-1')
  assert.equal(requests.get('job-2'), 'manual-request-2')

  requests.complete('job-1')
  assert.equal(requests.get('job-1'), 'manual-request-3')
})

test('保存失败保留同一 payload 并阻止离开，重试成功后才放行', async () => {
  const requests = []
  const states = []
  let attempts = 0
  const autosave = createScheduledAgentAutosave({
    delay: 60_000,
    async persist(request) {
      requests.push(structuredClone(request))
      attempts += 1
      if (attempts === 1) throw new Error('网络中断')
      return { id: request.jobId, ...request.payload }
    },
    onPersisted() {},
    onState(next) {
      states.push(next)
    }
  })

  autosave.queue({ payload: { name: '任务', prompt: '不可丢失' }, error: '' }, 'job-1')

  assert.equal(await autosave.flush(), false)
  assert.match(states.at(-1).error, /网络中断/)
  assert.equal(await autosave.flush(), true)
  assert.equal(requests.length, 2)
  assert.deepEqual(requests[0], requests[1])
})

test('保存请求在途时出现非法编辑，旧回包不能覆盖状态或允许离开', async () => {
  const response = deferred()
  const states = []
  const autosave = createScheduledAgentAutosave({
    delay: 60_000,
    persist: () => response.promise,
    onPersisted() {},
    onState(next) {
      states.push(next.state)
    }
  })

  autosave.queue({ payload: { name: '任务', prompt: '合法内容' }, error: '' }, 'job-1')
  const flushing = autosave.flush()
  autosave.queue({ payload: null, error: '任务指令不能为空' }, 'job-1')
  response.resolve({ id: 'job-1', name: '任务', prompt: '合法内容' })

  assert.equal(await flushing, false)
  assert.equal(states.at(-1), 'invalid')
  assert.equal(await autosave.flush(), false)
})

test('编辑只提交本地变动，保留其他客户端的更新，并跳过撤销后的空变更', async () => {
  const baseline = { name: '原名', prompt: '原指令', target: 'new' }
  const server = { ...baseline, prompt: 'Agent 已修改' }
  const patches = []
  const published = []
  const autosave = createScheduledAgentAutosave({
    async persist({ payload }) {
      patches.push(payload)
      Object.assign(server, payload)
      return { id: 'job', ...server }
    },
    onPersisted(job) { published.push(job) },
    onState() {}
  })
  for (const fields of [{}, { name: '新名' }, { name: '新名', target: 'new_once' }]) {
    autosave.queue({ baseline, payload: { ...baseline, ...fields } }, 'job')
    assert.equal(await autosave.flush(), true)
  }
  autosave.queue({ baseline, payload: { ...baseline, name: '新名', target: 'new_once' } }, 'job')
  assert.equal(await autosave.flush(), true)
  assert.equal(published.length, 2)
  assert.deepEqual(patches, [{ name: '新名' }, { target: 'new_once' }])
  assert.equal(server.prompt, 'Agent 已修改')
})

test('PATCH 回包丢失后撤销，仅重送未确认字段', async () => {
  const baseline = { name: '旧名', prompt: '旧指令' }
  const patches = []
  const autosave = createScheduledAgentAutosave({
    async persist({ payload }) {
      patches.push(payload)
      if (patches.length === 1) throw new Error('响应丢失')
      return { id: 'job', ...baseline }
    },
    onPersisted() {},
    onState() {}
  })
  autosave.queue({ baseline, payload: { ...baseline, name: '新名' } }, 'job')
  assert.equal(await autosave.flush(), false)
  autosave.queue({ baseline, payload: baseline }, 'job')
  assert.equal(await autosave.flush(), true)
  assert.deepEqual(patches, [{ name: '新名' }, { name: '旧名' }])
})

test('错误的 PATCH 回执不能更新列表或保存基线', async () => {
  const requests = []
  const persisted = []
  const autosave = createScheduledAgentAutosave({
    async persist(request) {
      requests.push(request)
      if (requests.length === 1) return '<p>代理页面</p>'
      return { id: request.jobId, ...request.payload }
    },
    onPersisted: job => persisted.push(job),
    onState() {}
  })
  autosave.queue({ baseline: { name: '旧名' }, payload: { name: '新名' } }, 'job-1')
  assert.equal(await autosave.flush(), false)
  assert.deepEqual(persisted, [])
  assert.equal(await autosave.flush(), true)
  assert.deepEqual(requests[0], requests[1])
  assert.deepEqual(persisted, [{ id: 'job-1', name: '新名' }])
})

test('列表确认任务已删除后，迟到的 PATCH 错误不能阻止离开', async () => {
  const response = deferred()
  const states = []
  const autosave = createScheduledAgentAutosave({
    persist: () => response.promise,
    onPersisted() { assert.fail('已删除任务不能发布更新') },
    onState(next) { states.push(next.state) }
  })
  autosave.queue({ payload: { name: '已删除任务' } }, 'deleted')
  const saving = autosave.flush()
  autosave.leaveEditor()
  response.reject(Object.assign(new Error('任务不存在'), { status: 404 }))
  await saving
  assert.equal(await autosave.flush(), true)
  assert.deepEqual(states, ['dirty', 'saving', 'idle'])
})

test('撤销脚本路径改动后，只发送实际更改的字段', async () => {
  const baseline = { name: '旧名称', check_script_path: 'original.sh' }
  const server = { ...baseline, check_script_path: 'changed.sh' }
  const patches = []
  const autosave = createScheduledAgentAutosave({
    async persist({ jobId, payload }) {
      patches.push(payload)
      return { id: jobId, ...Object.assign(server, payload) }
    },
    onPersisted() {},
    onState() {}
  })
  autosave.queue({ baseline, payload: { name: '新名称', check_script_path: baseline.check_script_path } }, 'job')
  assert.equal(await autosave.flush(), true)
  assert.deepEqual(patches, [{ name: '新名称' }])
  assert.equal(server.check_script_path, 'changed.sh')
})
