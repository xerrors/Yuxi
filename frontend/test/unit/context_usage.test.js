import assert from 'node:assert/strict'
import test from 'node:test'

import {
  calculateContextRatio,
  resolveContextUsageSummary,
  getContextUsageSegments,
  getModelUsageItems,
  formatTokenCount,
  formatContextToken,
  formatContextUsageTooltip,
  getContextUsageTone,
  resolveContextPressureTokens,
  shouldSuggestContextCompression
} from '../../src/modules/session/model/contextUsage.js'

test('formatContextToken: 正确格式化 K / M 及普通数值', () => {
  assert.equal(formatContextToken(0), '0')
  assert.equal(formatContextToken(-10), '0')
  assert.equal(formatContextToken(null), '0')
  assert.equal(formatContextToken(undefined), '0')
  assert.equal(formatContextToken(500), '500')
  assert.equal(formatContextToken(51800), '51.8K')
  assert.equal(formatContextToken(168000), '168K')
  assert.equal(formatContextToken(1000000), '1M')
  assert.equal(formatContextToken(2560000), '2.56M')
})

test('calculateContextRatio: 比例计算与上下界限制', () => {
  assert.equal(calculateContextRatio(50, 100), 0.5)
  assert.equal(calculateContextRatio(150, 100), 1.0)
  assert.equal(calculateContextRatio(-10, 100), 0)
  assert.equal(calculateContextRatio(50, null), 0)
  assert.equal(calculateContextRatio(50, 0), 0)
  assert.equal(calculateContextRatio(50, 100, 0.308), 0.308)
  assert.equal(calculateContextRatio(50, 100, 1.5), 1.0)
})

test('formatContextUsageTooltip: 生成规范的上下文使用提示文本', () => {
  assert.equal(
    formatContextUsageTooltip({
      usedTokens: 51800,
      limitTokens: 168000,
      ratio: 51800 / 168000
    }),
    '30.8% · 51.8K/168K 上下文已使用'
  )

  assert.equal(
    formatContextUsageTooltip({
      usedTokens: 0,
      limitTokens: 128000
    }),
    '0.0% · 0/128K 上下文已使用'
  )

  assert.equal(
    formatContextUsageTooltip({
      usedTokens: 1200,
      limitTokens: null
    }),
    '1.2K 上下文已使用'
  )

  assert.equal(
    formatContextUsageTooltip({
      usedTokens: 0,
      limitTokens: null
    }),
    '0.0% · 0 上下文已使用'
  )

  assert.equal(
    formatContextUsageTooltip({
      customTitle: '自定义提示'
    }),
    '自定义提示'
  )
})

test('getContextUsageTone: 根据占比返回正常/警告/危险色调', () => {
  assert.equal(getContextUsageTone(0.3), 'is-normal')
  assert.equal(getContextUsageTone(0.74), 'is-normal')
  assert.equal(getContextUsageTone(0.75), 'is-warning')
  assert.equal(getContextUsageTone(0.89), 'is-warning')
  assert.equal(getContextUsageTone(0.9), 'is-danger')
  assert.equal(getContextUsageTone(1.0), 'is-danger')
})

test('resolveContextPressureTokens: 优先使用回复完成后的下一轮估算', () => {
  assert.equal(
    resolveContextPressureTokens({ next_llm_input_tokens: 170, llm_input_tokens: 120 }),
    170
  )
  assert.equal(resolveContextPressureTokens({ llm_input_tokens: 120 }), 120)
  assert.equal(resolveContextPressureTokens({ next_llm_input_tokens: null }), null)
  assert.equal(resolveContextPressureTokens(null), null)
})

test('shouldSuggestContextCompression: 只在达到 85% 派生提示线时建议压缩', () => {
  assert.equal(shouldSuggestContextCompression(0.849), false)
  assert.equal(shouldSuggestContextCompression(0.85), true)
})

test('上下文详情与输入环使用下一轮压力，优先压缩阈值并限制比例', () => {
  assert.deepEqual(
    resolveContextUsageSummary({
      next_llm_input_tokens: 90,
      llm_input_tokens: 60,
      summary_trigger_tokens: 100,
      context_window: 200
    }),
    { usedTokens: 90, limitTokens: 100, ratio: 0.9, stackTotal: 60 }
  )
  assert.equal(resolveContextUsageSummary({ llm_input_tokens: 300, context_window: 200 }).ratio, 1)
  assert.equal(formatTokenCount(2048), '2K')
})

test('缺失遥测保留未知占比，旧消息统计回退不把已压缩消息计入占用', () => {
  const usage = {
    system_tokens: 10,
    tools_tokens: 20,
    llm_messages_tokens: 40,
    summary_active: true,
    summary_message_tokens: 5,
    state_messages_tokens: 90,
    context_window: 100
  }
  assert.deepEqual(resolveContextUsageSummary(usage), {
    usedTokens: 70,
    limitTokens: 100,
    ratio: null,
    stackTotal: 70
  })
  assert.equal(getContextUsageSegments(usage).find((item) => item.key === 'messages').value, 35)
  assert.equal(getContextUsageSegments(usage).find((item) => item.key === 'cut').value, 50)
  assert.deepEqual(resolveContextUsageSummary(null), {
    usedTokens: 0,
    limitTokens: null,
    ratio: null,
    stackTotal: 0
  })
})


test('按配置模型合并用量和采样，保留悬浮明细', () => {
  const spec = 'fixture/model'
  const model = {
    configured_model_spec: spec,
    configured_model_id: spec,
    response_model_ids: [spec, 'upstream/model']
  }
  const bucket = {
    model,
    model_call_count: 3,
    usage: { input_tokens: 1024, output_tokens: 512, total_tokens: 2048, output_token_details: { reasoning: 64 } },
    cache_observed_call_count: 2,
    cache_read_input_tokens: 512,
    uncached_input_tokens: 512,
    cache_hit_ratio: 0.5
  }
  const sample = { average_ttft_ms: 4200, ttft_samples: 2, output_tokens_per_second: 99.6, tps_samples: 1 }
  const [item] = getModelUsageItems({ thread: { models: { [spec]: bucket } } }, { [spec]: sample })

  assert.deepEqual(
    [item.name, item.responseModel, item.callCount, item.tokenLabel, item.ttftLabel, item.tpsLabel, item.cacheHitLabel],
    [spec, 'upstream/model', 3, '2K', '4.2s', '99.6', '50%']
  )
  assert.deepEqual([item.ttftSamples, item.tpsSamples], [2, 1])
  assert.deepEqual(item.detail.split('\n'), [
    'Token 用量 2K', '输入 1K', '缓存命中 50%', '未缓存输入 512', '缓存读取 512', '输出 512', '推理 64'
  ])
})

test('区分缺失数据与零缓存命中率，计时采样独立成卡', () => {
  const models = {
    unattributed: { usage: { input_tokens: 10, output_tokens: 5 }, cache_hit_ratio: 0 },
    observed: { cache_observed_call_count: 1, cache_hit_ratio: 0 }
  }
  const metrics = { 'fixture:timing': { average_ttft_ms: 100, output_tokens_per_second: 20 } }
  const items = getModelUsageItems({ thread: { models } }, metrics)

  assert.deepEqual(items.map(item => [item.name, item.tokenLabel, item.ttftLabel, item.tpsLabel, item.cacheHitLabel]), [
    ['unattributed', '15', '--', '--', '--'],
    ['observed', '-', '--', '--', '0%'],
    ['fixture:timing', '-', '100ms', '20.0', '--']
  ])
  assert.doesNotMatch(items[0].detail, /缓存/)
  assert.match(items[1].detail, /缓存命中 0%/)
})
