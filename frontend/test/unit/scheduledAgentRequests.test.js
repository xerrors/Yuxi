import assert from 'node:assert/strict'
import test from 'node:test'

import {
  createRetriableRequestIds,
  isUnknownRequestResult,
  scheduledAgentPatch
} from '../../src/modules/agents/ui/scheduledAgentRequests.js'

test('立即运行失败时保留 request id，完成后才生成新请求', () => {
  let sequence = 0
  const requests = createRetriableRequestIds(() => `manual-request-${++sequence}`)

  assert.equal(requests.has('job-1'), false)
  assert.equal(requests.get('job-1'), 'manual-request-1')
  assert.equal(requests.has('job-1'), true)
  assert.equal(requests.get('job-1'), 'manual-request-1')
  assert.equal(requests.get('job-2'), 'manual-request-2')

  requests.complete('job-1')
  assert.equal(requests.has('job-1'), false)
  assert.equal(requests.get('job-1'), 'manual-request-3')
})

test('编辑只提交有改动的字段，保留明确清空的值', () => {
  const baseline = { name: '原名', prompt: '原描述', check_script_path: 'old.sh', ends_at: null }
  const draft = { ...baseline, name: '新名', check_script_path: null }

  assert.deepEqual(scheduledAgentPatch(baseline, draft), { name: '新名', check_script_path: null })
  assert.deepEqual(scheduledAgentPatch(baseline, baseline), {})
})

test('PATCH 回包丢失后撤销，仅重送未确认字段', () => {
  const baseline = { name: '旧名', prompt: '旧描述', check_script_path: null }
  const uncertainFields = new Set(['name'])

  assert.equal(isUnknownRequestResult(new Error('响应丢失')), true)
  assert.equal(isUnknownRequestResult({ status: 409 }), false)
  assert.deepEqual(scheduledAgentPatch(baseline, baseline, uncertainFields), { name: '旧名' })
})
