import assert from 'node:assert/strict'
import test from 'node:test'

import {
  buildProjectSessionGroups,
  deriveProjectWorkStatus
} from '../../src/modules/projects/model/projectSessionGroups.js'

test('项目工作状态与未读独立，人工等待优先于执行中', () => {
  const projects = [{ id: 'project', status: 'active', selection_status: 'selectable' }]
  const sessions = [
    { id: 'research', status: 'in_progress', yuxi: { project_id: 'project', unread: true } },
    { id: 'approval', status: 'requires_action', yuxi: { project_id: 'project', unread: false } }
  ]
  const group = buildProjectSessionGroups(projects, sessions).groups[0]
  assert.equal(group.status, 'requires_action')
  assert.equal(group.unread, true)
  assert.equal(deriveProjectWorkStatus(sessions.slice(0, 1)), 'in_progress')
  assert.equal(deriveProjectWorkStatus([{ status: 'completed' }]), 'completed')
  assert.equal(deriveProjectWorkStatus([]), 'idle')
})

test('项目视图按项目顺序分组并把 implicit 对话放在最后', () => {
  const projects = [
    { id: 'project-a', name: 'Yuxi', selection_status: 'selectable', status: 'active' },
    { id: 'project-b', name: '论文', selection_status: 'selectable', status: 'active' },
    { id: 'deleted', name: '已删除', selection_status: 'selectable', status: 'deleted' }
  ]
  const sessions = [
    { id: 'implicit', yuxi: { project_id: 'implicit-project' }, updated_at: '2026-08-30T12:00:00Z' },
    { id: 'project-b-chat', yuxi: { project_id: 'project-b' }, updated_at: '2026-08-30T11:00:00Z' },
    { id: 'project-a-old', yuxi: { project_id: 'project-a' }, updated_at: '2026-08-30T10:00:00Z' },
    {
      id: 'project-a-pinned',
      yuxi: { project_id: 'project-a', is_pinned: true },
      updated_at: '2026-08-29T10:00:00Z'
    },
    { id: 'deleted-chat', yuxi: { project_id: 'deleted' }, updated_at: '2026-08-30T09:00:00Z' }
  ]

  const result = buildProjectSessionGroups(projects, sessions)

  assert.deepEqual(
    result.groups.map((group) => group.project.id),
    ['project-a', 'project-b']
  )
  assert.deepEqual(
    result.groups[0].sessions.map((session) => session.id),
    ['project-a-pinned', 'project-a-old']
  )
  assert.deepEqual(
    result.otherSessions.map((session) => session.id),
    ['implicit', 'deleted-chat']
  )
})

test('无项目时全部对话仍可在最近分组读取', () => {
  const sessions = [{ id: 'thread-1', yuxi: { project_id: 'implicit' }, created_at: 1788019200 }]

  const result = buildProjectSessionGroups([], sessions)

  assert.deepEqual(result.groups, [])
  assert.equal(result.otherSessions[0].id, 'thread-1')
})

test('最近分组保持按创建时间排序且不受更新时间影响', () => {
  const sessions = [
    {
      id: 'older-renamed', yuxi: {},
      created_at: 1787997600,
      updated_at: '2026-09-01T10:00:00Z'
    },
    {
      id: 'newer-created', yuxi: {},
      created_at: 1788084000,
      updated_at: '2026-08-30T10:00:00Z'
    }
  ]

  const result = buildProjectSessionGroups([], sessions)

  assert.deepEqual(
    result.otherSessions.map((session) => session.id),
    ['newer-created', 'older-renamed']
  )
})
