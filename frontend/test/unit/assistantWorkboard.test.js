import test from 'node:test'
import assert from 'node:assert/strict'
import { groupWorkboardChanges, workboardDayLabel } from '../../src/modules/agents/model/assistantWorkboard.js'
import { workboardChangeContent, workboardGithubLinks, workboardTextParts } from '../../src/modules/agents/model/assistantGithub.js'
import { relatedResourceGroups, resourceMetadata } from '../../src/modules/agents/model/assistantRecordResources.js'

test('事项动态按工作台时区分组，日期筛选包含跨月的实际发生日期', () => {
  const changes = [
    { kind: 'task', id: 'early', title: '整理材料', at: '2026-12-31T15:59:00Z', text: '已经交付' },
    { kind: 'task', id: 'event', title: '分享会', at: '2026-12-31T16:00:00Z', text: '已经改期', line: 8, resources: [{ ref: 'inbox:example' }] },
    { kind: 'task', id: 'done', title: '筹备分享会', at: '2027-01-01T00:01:00+08:00', text: '已结束', line: 14 },
    { kind: 'task', id: 'next', title: '后续事项', at: '2027-01-02T01:00:00+08:00', text: '等对方确认' }
  ]
  const timezone = 'Asia/Shanghai'
  const groups = groupWorkboardChanges(changes, timezone, { from: '2026-12-31', to: '2027-01-01' })
  assert.deepEqual(groups.map(group => [group.day, group.entries.map(entry => entry.id)]), [
    ['2027-01-01', ['done', 'event']], ['2026-12-31', ['early']]
  ])
  assert.deepEqual(groupWorkboardChanges(changes, timezone, { query: ' 改期 ' }), [
    { day: '2027-01-01', entries: [changes[1]] }
  ])
  assert.equal(workboardDayLabel(groups[1].day, groups[0].day), '昨天 · 2026年12月31日')
})

test('事项引用按仓库和编号定位，同号、未知编号和外部链接中的片段不误跳', () => {
  const watch = { kind: 'github_watch', condition_ref: 'github:org/repo#12' }
  const reference = { ref: 'github:org/repo#12' }
  const links = workboardGithubLinks([watch, reference, { ref: 'github:other/repo#12' }, { ref: 'github:org/repo#13' }])
  const text = '合并 Org/Repo#12，关闭 #13。#12 #133 https://example.org/a#13 other/site#13'
  assert.deepEqual(workboardTextParts(text, links).filter(part => part.link).map(part => part.link.url), [
    'https://github.com/org/repo/issues/12', 'https://github.com/org/repo/issues/13'
  ])
  assert.equal(workboardGithubLinks([reference, watch]).get('#12').name, 'org/repo#12')
  assert.equal(workboardGithubLinks([watch]).get('#12').url, 'https://github.com/org/repo/issues/12')
})

test('完整 GitHub 地址缩成仓库和编号，访问时保留评论锚点', () => {
  const url = 'https://github.com/Example/project/pull/51#issuecomment-42'
  const parts = workboardTextParts(`见 ${url}。https://github.com.example.org/Example/project/pull/51`, new Map())
  assert.equal(parts[1].text, 'Example/project#51')
  assert.equal(parts[1].link.url, url)
  assert.equal(parts.filter(part => part.link).length, 1)
})

test('进展只保留未在当前正文出现的关联，同一仓库的预约和编号共用入口', () => {
  const resources = [
    { ref: 'github:one/project#8' },
    { ref: 'wakeup:watch', kind: 'github_watch', condition_ref: 'github:one/project#8' },
    { ref: 'github:two/other#8' },
    { ref: 'task:review' }
  ]
  const links = workboardGithubLinks(resources)
  const change = { text: '已关闭 one/project#8。' + '进展'.repeat(60) + '见 two/other#8。', resources }
  const preview = workboardChangeContent(change, links, false)
  assert.equal(preview.collapsible, true)
  assert.deepEqual(preview.resources, resources.slice(2))
  const full = workboardChangeContent(change, links, true)
  assert.equal(full.parts.map(part => part.text).join(''), change.text)
  assert.deepEqual(full.resources, [resources[3]])
})

test('关联按仓库保留同号条目，保留显式关联的普通计划并排除单独展示的预约', () => {
  const resources = [
    { type: 'github', ref: 'github:one/project#8' },
    { type: 'schedule', ref: 'schedule:check' },
    { type: 'github', ref: 'github:two/other#8' },
    { type: 'github', ref: 'github:one/project#10' },
    { type: 'schedule', ref: 'schedule:remind' },
    { type: 'wakeup', ref: 'wakeup:watch', kind: 'github_watch', condition_ref: 'github:one/project#8' }
  ]
  const groups = relatedResourceGroups({ resources }, workboardGithubLinks(resources))
  assert.deepEqual(groups.map(group => group.entries.map(item => item.ref)), [
    ['schedule:check', 'schedule:remind'], ['github:one/project#8', 'github:one/project#10'], ['github:two/other#8']
  ])
})

test('计划已启用时仍保留上次执行失败，跨天展示按工作台时区计算', () => {
  const plan = {
    type: 'schedule', status: 'active', next_run_at: '2026-12-16T16:30:00Z',
    last_run: { status: 'failed', error: '本次运行失败' }
  }
  const { details, errors } = resourceMetadata(plan, 'Asia/Shanghai', '2026-12-16')
  assert.equal(details[0].title, '2026-12-17 00:30')
  assert.equal(details[1].tone, 'danger')
  assert.deepEqual(errors, [plan.last_run.error])
  const paused = { type: 'schedule', status: 'paused', last_run: { status: 'completed' } }
  assert.deepEqual(resourceMetadata(paused, 'Asia/Shanghai', '2026-12-16').details.map(detail => detail.tone), ['success'])
})
