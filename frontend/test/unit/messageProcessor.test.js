import assert from 'node:assert/strict'
import test from 'node:test'

import { MessageProcessor } from '../../src/modules/session/model/messageProcessor.js'

test('流式与历史只消费统一展示字段，不解释供应商元数据', () => {
  for (const message of [
    { content: 'OK', reasoning_content: '先检查。' },
    { content: 'OK', reasoning_content: '先检查。', content_blocks: [{ type: 'reasoning', reasoning: '先检查。' }] }
  ]) {
    assert.deepEqual(MessageProcessor.parseAssistantMessageBody(message), { content: 'OK', reasoningContent: '先检查。' })
  }
  assert.deepEqual(MessageProcessor.parseAssistantMessageBody({
    content: 'OK', additional_kwargs: { reasoning_content: '不在页面恢复' },
    content_blocks: [{ type: 'reasoning', reasoning: '不在页面恢复' }]
  }), { content: 'OK', reasoningContent: '' })

})

test('交付物只归属于调用 present_artifacts 的对话', () => {
  const artifactSession = {
    messages: [
      {
        type: 'ai',
        tool_calls: [
          {
            name: 'present_artifacts',
            tool_call_result: { content: '已将交付物展示给用户' },
            args: JSON.stringify({
              filepaths: [
                '/home/user/workspace/outputs/bubble_sort.py',
                '/home/user/workspace/outputs/bubble_sort.js'
              ]
            })
          },
          {
            function: { name: 'present_artifacts' },
            status: 'success',
            args: { filepaths: ['/home/user/workspace/outputs/bubble_sort.py'] }
          }
        ]
      }
    ]
  }
  const laterSession = {
    messages: [{ type: 'human', content: '运行 Python 的' }]
  }

  assert.deepEqual(MessageProcessor.extractArtifactsFromMessageGroup(artifactSession), [
    '/home/user/workspace/outputs/bubble_sort.py',
    '/home/user/workspace/outputs/bubble_sort.js'
  ])
  assert.deepEqual(MessageProcessor.extractArtifactsFromMessageGroup(laterSession), [])
})

test('交付物忽略历史图片类型，保序去重，失败与待执行调用不展示', () => {
  const group = {
    messages: [
      {
        type: 'ai',
        tool_calls: [
          {
            name: 'present_artifacts',
            status: 'success',
            args: { filepaths: ['/a.png', '/report.md'] }
          },
          {
            function: {
              name: 'present_artifacts',
              arguments: JSON.stringify({ filepaths: ['/a.png'], type: 'image' })
            },
            status: 'success'
          },
          {
            name: 'present_artifacts',
            status: 'error',
            args: { filepaths: ['/missing.png'], type: 'image' },
            tool_call_result: { content: 'Error: 文件不存在' }
          },
          { name: 'present_artifacts', args: { filepaths: ['/pending.png'], type: 'image' } },
          {
            name: 'present_artifacts',
            args: { filepaths: ['/failed.png'], type: 'image' },
            tool_call_result: { status: 'error', content: 'Error: 文件不存在' }
          },
          { name: 'present_artifacts', status: 'success', args: '{invalid' }
        ]
      }
    ]
  }
  assert.deepEqual(MessageProcessor.extractArtifactsFromMessageGroup(group), [
    '/a.png',
    '/report.md'
  ])
})

test('旧消息按当前可见库名筛选摘录，网页按网址去重，两类来源各按分数排序', () => {
  const chunkA = {
    content: 'A',
    score: 0.9,
    metadata: { source: 'doc-a', chunk_id: 'c1', file_id: 'f1', chunk_index: 1 }
  }
  const chunkB = {
    content: 'B',
    score: 0.4,
    metadata: { source: 'doc-b', chunk_id: 'c2', file_id: 'f2', chunk_index: 2 }
  }
  const result = (name, content) => ({ name, tool_call_result: { content } })
  const toolCalls = [
    result('LightGraphKB', JSON.stringify({ data: { chunks: [chunkB] } })),
    result('财税库', JSON.stringify([chunkA, { ...chunkA, score: 0.8 }])),
    result('not_kb_tool', JSON.stringify([{ content: 'X', score: 0.99, metadata: { chunk_id: 'cx' } }])),
    result('DifyKB', 'not-json'),
    result('Tavily_Search', {
      results: [
        { title: '首次', url: 'https://example.org/1' },
        { title: '高分', url: 'https://example.org/2', score: 0.9 },
        { title: '重复', url: 'https://example.org/1', score: 1 }
      ]
    })
  ]
  const group = { messages: [{ type: 'ai', tool_calls: toolCalls }] }
  const { knowledgeChunks: chunks, webSources } = MessageProcessor.extractSourcesFromMessageGroup(
    group, new Set(['财税库', 'DifyKB', 'LightGraphKB'])
  )
  assert.deepEqual(webSources.map((item) => item.title), ['高分', '首次'])
  assert.equal(MessageProcessor.extractSourcesFromMessageGroup(group).knowledgeChunks.length, 0)

  assert.deepEqual(
    chunks.map((chunk) => [chunk.kb_name, chunk.content, chunk.metadata.chunk_id, chunk.score]),
    [
      ['财税库', 'A', 'c1', 0.9],
      ['LightGraphKB', 'B', 'c2', 0.4]
    ]
  )
})

test('排队输入各自成组，历史回答保留原始正文', () => {
  const runGroups = MessageProcessor.convertServerHistoryToMessages([
    { type: 'human', content: '排队输入一' },
    { type: 'human', content: '排队输入二' },
    { type: 'ai', content: '这是 Python 版本', run_id: 'run-1' }
  ])

  assert.equal(runGroups.length, 3)
  assert.equal(runGroups[0].messages.length, 1)
  assert.equal(runGroups[0].messages[0].content, '排队输入一')
  assert.equal(runGroups[1].messages.length, 1)
  assert.equal(runGroups[1].messages[0].content, '排队输入二')
  assert.equal(runGroups[2].messages.at(-1).content, '这是 Python 版本')
  assert.equal(runGroups[2].status, 'finished')

  assert.deepEqual(
    MessageProcessor.parseAssistantMessageBody({
      type: 'ai',
      content: '<think>推理过程</think>最终答案'
    }),
    { content: '<think>推理过程</think>最终答案', reasoningContent: '' }
  )
})

test('History 按 Run ID 分组，保留零消息 Run、续写和无关联旧消息', () => {
  const runs = [
    { id: 'run-a', status: 'completed', timing: { created_at: '2026-09-05T00:00:00Z' } },
    { id: 'run-resume', run_type: 'resume', created_by_run_id: 'run-a', status: 'completed', timing: { created_at: '2026-09-05T00:00:01Z' } },
    { id: 'run-empty', status: 'failed', timing: { created_at: '2026-09-05T00:00:02Z' } }
  ]
  const history = [
    { id: 'h', type: 'human', run_id: 'run-a', content: '问题' },
    { id: 'resume', type: 'ai', run_id: 'run-resume', content: '续写' },
    { id: 'a', type: 'ai', run_id: 'run-a', content: '首次回答' },
    { id: 'old', type: 'ai', content: '没有 Run 的旧回答', created_at: '2026-09-04T00:00:00Z' }
  ]
  const original = structuredClone(history)
  const groups = MessageProcessor.convertServerHistoryToMessages(history, runs)
  assert.deepEqual(groups.map((group) => group.run?.id), [undefined, 'run-a', 'run-resume', 'run-empty'])
  assert.deepEqual(groups[1].messages.map((message) => message.id), ['h', 'a'])
  assert.equal(groups[2].messages[0].content, '续写')
  assert.equal(groups[3].messages.length, 0)
  assert.equal(groups[3].run.status, 'failed')
  assert.equal(groups[0].messages[0].id, 'old')
  assert.deepEqual(history, original)
})
