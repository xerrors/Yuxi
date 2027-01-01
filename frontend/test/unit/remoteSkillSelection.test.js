import assert from 'node:assert/strict'
import test from 'node:test'
import { effectScope } from 'vue'
import {
  createRemoteSkillList,
  groupRemoteSkills
} from '../../src/modules/extensions/model/remoteSkillSelection.js'

test('换仓库后不能提交上次的选择，迟到的拉取结果也不能恢复旧选择', async (t) => {
  const scope = effectScope()
  t.after(() => scope.stop())
  const list = scope.run(() => createRemoteSkillList({ query: 'team/a' }))
  await list.load(async () => ({ data: [{ name: 'old' }] }))
  assert.deepEqual(groupRemoteSkills(list.selected).map(({ source, skills }) => [source, skills]), [
    ['team/a', ['old']]
  ])

  const late = Promise.withResolvers()
  const pending = list.load(() => late.promise)
  list.query = 'team/b'
  assert.deepEqual(groupRemoteSkills(list.selected), [])
  await list.load(async () => ({ data: [{ name: 'new' }] }))
  late.resolve({ data: [{ name: 'old' }] })
  await pending
  assert.deepEqual(groupRemoteSkills(list.selected).map(({ source, skills }) => [source, skills]), [
    ['team/b', ['new']]
  ])
})

test('搜索结果中的同名技能按来源准备，反选排除已有选择', async (t) => {
  const scope = effectScope()
  t.after(() => scope.stop())
  const list = scope.run(() => createRemoteSkillList({ query: 'notes', search: true }))
  await list.load(async () => ({
    data: [
      { source: 'team/a', name: 'notes' },
      { source: 'team/b', name: 'notes' },
      { source: 'team/a', name: 'other' },
      { source: 'team/a', name: 'notes' }
    ]
  }))
  list.toggle(list.items[2])
  list.selectAll(true)
  assert.deepEqual(groupRemoteSkills(list.selected).map(({ source, skills }) => [source, skills]), [
    ['team/a', ['notes']],
    ['team/b', ['notes']]
  ])
})
