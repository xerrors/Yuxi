import assert from 'node:assert/strict'
import test from 'node:test'

import {
  filterProjects,
  projectNameFromPath
} from '../../src/modules/projects/model/projectSelection.js'

test('Project 搜索按名称过滤且无匹配时返回空列表', () => {
  const projects = [{ name: 'Desktop' }, { name: '论文写作' }, { name: 'Agent Skills' }]

  assert.deepEqual(filterProjects(projects, '  agent  '), [{ name: 'Agent Skills' }])
  assert.deepEqual(filterProjects(projects, '不存在'), [])
  assert.equal(filterProjects(projects, ''), projects)
})

test('项目名称从目录路径末段派生', () => {
  assert.equal(projectNameFromPath('/Paper'), 'Paper')
  assert.equal(projectNameFromPath('/a/b/我的项目'), '我的项目')
  assert.equal(projectNameFromPath('/trailing/'), 'trailing')
})

test('保留完整目录名，无有效末段时返回空', () => {
  const longName = 'x'.repeat(180)
  assert.equal(projectNameFromPath(`/${longName}`), longName)
  assert.equal(projectNameFromPath('/'), '')
  assert.equal(projectNameFromPath(''), '')
})
